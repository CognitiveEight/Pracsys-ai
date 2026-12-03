"""
Pydantic schemas for socket event data validation.
Updated to match backend Socket.IO specification.
"""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

# ============================================================================
# Backend Event Payload Schemas (Server → AI)
# ============================================================================


class EvidenceFilePayload(BaseModel):
    """
    Schema for evidence file in workspace payloads.
    Matches backend workspace_created and workspace_sync event structure.
    When backend sends isDeleted: true, the document should be removed from vector store.
    """

    originalName: str  # Original filename
    storeFileName: str  # GCS stored filename with UUID
    filename: str  # Display filename with annexure prefix
    extension: str  # File extension
    fileHash: str  # SHA-256 hash
    url: str  # GCS pre-signed URL
    path: str  # GCS storage path
    uploadedAt: str  # ISO date string
    id: Optional[str] = Field(
        None, alias="_id"
    )  # MongoDB ObjectId (maps to backend's _id)
    isDeleted: Optional[bool] = Field(
        False, alias="isDeleted"
    )  # True when user deleted this document

    class Config:
        populate_by_name = True


class WorkspaceCreatedPayload(BaseModel):
    """
    Schema for workspace_created event (Server → AI_Maverick).
    Emitted to ai_service room when new workspace is created.
    Optional customInstructions: structure (Default|Bullet Points|Paragraphs),
    tone (Default(Empathetic)|Formal|Assertive), description (free text).
    """

    workspaceId: str
    userId: str
    title: str
    workspaceRole: str
    evidenceFiles: List[EvidenceFilePayload] = []
    createdAt: str  # ISO timestamp
    structure: Optional[str] = None  # Default | Bullet Points | Paragraphs
    tone: Optional[str] = None  # Default(Empathetic) | Formal | Assertive
    description: Optional[str] = (
        None  # Optional custom description, e.g. "Use Indian legal terms only"
    )

    class Config:
        populate_by_name = True


# ============================================================================
# currentState — the previously-emitted, user-curated panel state the frontend
# sends back inside workspace_sync so regeneration can tag each item as matched
# (carried over from before) vs new. Present only on a re-run trigger
# (upload/transcript/remove/objective change); omitted on plain rename/reset.
# Each sub-block is omitted when that feature is empty. The ``status`` field
# (approved/pending/rejected) is parsed but intentionally ignored — matching is
# by text/content only.
# ============================================================================


class CurrentStateTextItem(BaseModel):
    """One curated text item (missingInfo/risks/weaknesses/relevantJurisdiction)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    text: str
    status: Optional[str] = None  # approved | pending | rejected (ignored on match)


class CurrentStatePartyItem(BaseModel):
    """One curated relevant-party (matched by name)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    name: str


class CurrentStatePartiesGroup(BaseModel):
    """Relevant-parties grouped by curation status; flattened on match."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    approved: List[CurrentStatePartyItem] = []
    pending: List[CurrentStatePartyItem] = []


class CurrentStateDateItem(BaseModel):
    """One curated list-of-dates entry (matched by date + title)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    date: str
    title: str


class CurrentStateDatesGroup(BaseModel):
    """List-of-dates grouped by curation status; flattened on match."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    approved: List[CurrentStateDateItem] = []
    pending: List[CurrentStateDateItem] = []


class CurrentStateLawItem(BaseModel):
    """One curated applicable-law (matched by act + section; no prior id)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    act: str
    section: Optional[str] = None


class WorkspaceCurrentState(BaseModel):
    """
    Previously-emitted, user-curated panel state echoed back by the frontend.
    Every sub-block is optional (omitted when that feature is empty).
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    missingInfo: Optional[List[CurrentStateTextItem]] = None
    risks: Optional[List[CurrentStateTextItem]] = None
    weaknesses: Optional[List[CurrentStateTextItem]] = None
    relevantJurisdiction: Optional[List[CurrentStateTextItem]] = None
    relevantParties: Optional[CurrentStatePartiesGroup] = None
    listOfDates: Optional[CurrentStateDatesGroup] = None
    applicableLaws: Optional[List[CurrentStateLawItem]] = None


class WorkspaceParticipant(BaseModel):
    """
    One collaborator on a SHARED workspace (workspace sharing).

    Arrives inside ``workspace_sync.participants``. ``userId`` identifies the
    collaborator; the workspace's own ``userId`` stays the case OWNER.
    ``permission`` is ``edit`` or ``view`` — it is kept as a free string rather
    than a Literal so an unrecognised value degrades to read-only (see
    ``app/workspace/participants.py``) instead of rejecting the whole sync.
    """

    userId: str
    name: Optional[str] = None
    permission: Optional[str] = None  # "edit" | "view"

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class WorkspaceSyncPayload(BaseModel):
    """
    Schema for workspace_sync event (Server → AI_Maverick).
    Emitted to ai_service room when workspace is updated.
    When user deletes documents from Supporting Material, backend may send
    deletedDocumentIds so AI can remove them from vector store and regenerate strategy.
    workspaceRole is sent when user changes role (e.g. Edit Workspace → Mediator).
    Optional custom instructions: structure, tone, description (same as workspace_created).
    ``currentState`` carries the previously-emitted panel state so regeneration
    can tag items as matched vs new (see WorkspaceCurrentState).
    """

    workspaceId: str
    userId: str
    title: Optional[str] = None
    status: Optional[str] = None
    workspaceRole: Optional[str] = (
        None  # PETITIONER | RESPONDENT | MEDIATOR | ADJUDICATOR (from Edit Workspace)
    )
    evidenceFiles: Optional[List[EvidenceFilePayload]] = None
    deletedDocumentIds: Optional[List[str]] = (
        None  # Document IDs removed from Supporting Material
    )
    updatedAt: str  # ISO timestamp
    structure: Optional[str] = None
    tone: Optional[str] = None
    description: Optional[str] = None
    currentState: Optional[WorkspaceCurrentState] = (
        None  # Previously-curated panel state (present only on re-run triggers)
    )
    # Collaborator roster. ABSENT ENTIRELY (not an empty array) when the case
    # is not shared, which is how an un-share reaches this service — see
    # `set_participants(..., authoritative=True)` in app/workspace/participants.py.
    participants: Optional[List[WorkspaceParticipant]] = None

    class Config:
        populate_by_name = True


class WorkspaceVersionRestorePayload(WorkspaceSyncPayload):
    """
    Schema for workspace_version_restore event (Server → AI_Maverick).
    Emitted when the user restores the workspace to an earlier document version.

    Deliberately extends WorkspaceSyncPayload so both sides reuse the same
    evidence-file serialisation. Two additions:

    - ``versionId`` — the version being restored TO. Required: it keys this
      handler's own idempotency guard, which is separate from the
      workspace_sync fingerprint window because restoring back to a version
      seen minutes ago is a legitimate user action, not a replay.
    - ``restoredDocumentIds`` — documents coming back into evidence (a subset of
      ``evidenceFiles``). Advisory only.

    ``evidenceFiles`` is AUTHORITATIVE: it must carry the FULL surviving
    document set at the restored version. ``deletedDocumentIds`` and
    ``restoredDocumentIds`` are cross-checks — the handler diffs
    ``evidenceFiles`` against the live vector store and reconciles to that, so a
    partially-correct payload still converges on the right state.
    """

    versionId: str  # Version being restored to
    restoredDocumentIds: List[str] = []  # Documents returning to evidence (advisory)

    class Config:
        populate_by_name = True


class DocumentReloadTargetFile(EvidenceFilePayload):
    """The one document a ``document_reload_request`` re-reads.

    Same shape as any other evidence file — deliberately, because the reload is
    a RE-READ of a document that is already in evidence, not a new upload: the
    ``fileHash`` is unchanged and the same file appears again inside
    ``evidenceFiles``. Only ``url`` differs (the backend re-signs it) plus:

    - ``previousQualityScore`` — the readability score this service reported
      last time, or ``None`` if the document was never scored. Advisory: it is
      logged and audited so a reload can be judged against its predecessor, and
      never used to decide whether to re-ingest.
    """

    previousQualityScore: Optional[float] = None

    class Config:
        populate_by_name = True


class DocumentReloadRequestPayload(BaseModel):
    """
    Schema for document_reload_request event (Server → AI_Maverick).

    The user hit "reload" on one document in Supporting Material (or the
    backend did, because the document scored badly). The AI purges everything
    it holds for that document, re-fetches and re-extracts it, and re-runs the
    workspace feature suite over the FULL evidence set.

    - ``requestId`` de-dupes retries. The backend records the request in its AI
      ledger and re-sends on a stall or reconnect, so a re-send under the same
      id is expected rather than an error.
    - ``targetFile`` is the document being reloaded. It carries no document id
      of its own in the backend contract, so the handler resolves one (see
      ``_resolve_reload_document_id``) — an id-less reload cannot be ingested.
    - ``evidenceFiles`` is every ACTIVE file, so the feature re-run has full
      context. Nothing is being removed here, so no soft-deleted entries.
    - ``currentState`` is MANDATORY on this event: without it the re-run would
      wipe the items the lawyer already approved or rejected.
    - ``participants`` is context only (present on shared cases); access is
      enforced by the backend, and a reload says nothing about sharing, so the
      handler applies it non-authoritatively.
    """

    requestId: str  # 'dlr_<docId first 8>_<epochMs>' — de-dupes retries
    workspaceId: str
    userId: str  # always the case OWNER, shared or not
    title: Optional[str] = None
    status: Optional[str] = None
    workspaceRole: Optional[str] = None
    reason: Optional[str] = None  # 'user_requested' | 'poor_quality'
    targetFile: DocumentReloadTargetFile
    evidenceFiles: Optional[List[EvidenceFilePayload]] = None
    currentState: Optional[WorkspaceCurrentState] = None
    participants: Optional[List[WorkspaceParticipant]] = None
    timestamp: Optional[str] = None  # ISO timestamp

    class Config:
        populate_by_name = True


class StoppedByInfo(BaseModel):
    """Who actually clicked Stop — may be a collaborator, never re-keys state.

    ``name`` is personal data: it is accepted so the payload validates, and is
    never logged or written anywhere.
    """

    userId: str
    name: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class WorkspaceStopRequestPayload(BaseModel):
    """
    Schema for workspace_stop_request event (Server → AI_Maverick).

    The lawyer clicked Stop on a running update. FIRE-AND-FORGET: the backend
    never waits for a reply, stamps its own run stopped, and discards every
    feature response that arrives afterwards. This service's job is to stop
    paying for work nobody will see — cancel in-flight work, drop buffered
    deliveries (including the persisted buffer, so a restart cannot resurface
    them), and disarm recovery markers.

    - ``requestId`` — 'stp_<first 8 of workspaceId>_<epochMs>'. Re-sends under
      the same id are EXPECTED and swallowed.
    - ``userId`` — always the case OWNER, as on every other event.
    - ``stoppedBy`` — who clicked (may be a collaborator). Informational.
    - ``receivedFeatures`` — delivered and saved; settled. Informational.
    - ``pendingFeatures`` — abandoned. Decides whether an interrupted objective
      change is kept for a later ``workspace_resume_request``.
    - ``stoppedAt`` — ISO instant of the click; used to recognise a stale
      re-send that arrives after a newer run has already started.

    Every field except ``workspaceId`` is optional on purpose: a malformed stop
    must still cancel, because the moment a lawyer most wants Stop is when
    something is already wrong.
    """

    requestId: Optional[str] = None
    workspaceId: str
    userId: Optional[str] = None
    stoppedBy: Optional[StoppedByInfo] = None
    receivedFeatures: List[str] = []
    pendingFeatures: Optional[List[str]] = None
    stoppedAt: Optional[str] = None
    timestamp: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class WorkspaceResumeRequestPayload(BaseModel):
    """
    Schema for workspace_resume_request event (Server → AI_Maverick).

    The lawyer clicked "Finish update" on a stopped run. Produce EXACTLY the
    features in ``reEmitFeatures`` — no more — because the frontend arms one
    spinner per featureType declared in ``workspace:refresh`` and only a
    ``document_feature_response`` of that type clears it. The other features
    completed and are settled; re-sending them would overwrite good content.

    - ``requestId`` — 'rsm_<first 8 of workspaceId>_<epochMs>'. De-duped like
      ``document_reload_request``: a re-send while in flight or just completed
      is swallowed, a re-send after a failed attempt re-runs.
    - ``evidenceFiles`` — the FULL active document set (same shape as
      workspace_sync); authoritative, reconciled against the vector store.
    - ``currentState`` — required so the resumed features honour isMatched.
    - ``participants`` — same semantics as workspace_sync (absent = not shared).
    """

    requestId: Optional[str] = None
    workspaceId: str
    userId: str  # always the case OWNER
    title: Optional[str] = None
    status: Optional[str] = None
    workspaceRole: Optional[str] = None
    reEmitFeatures: List[str] = []
    evidenceFiles: Optional[List[EvidenceFilePayload]] = None
    currentState: Optional[WorkspaceCurrentState] = None
    participants: Optional[List[WorkspaceParticipant]] = None
    timestamp: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class TransferredUserInfo(BaseModel):
    """New owner details embedded in workspace_transferred."""

    id: str
    name: Optional[str] = None
    email: Optional[str] = None

    class Config:
        populate_by_name = True


class WorkspaceDeletedPayload(BaseModel):
    """
    Schema for workspace_deleted event (Server → AI_Maverick).

    The backend's erasure cascade does not reach this service: when a lawyer
    deletes a case, the backend drops its own records and files, but the copy
    embedded in our vector store is outside that cascade and used to survive
    indefinitely. This event is the instruction to erase it, so that "your case
    is deleted" is true of the AI's copy too.

    Three properties of this event drive the handler:

    - ``purgeAfter`` is ABSOLUTE and authoritative. Delete at or after that
      instant; never recompute it from ``purgeAfterDays`` (which is
      informational) or from a local clock offset. A timestamp rather than a
      duration means there is nothing to configure here and no clock-skew
      argument between the two services.
    - DUPLICATES ARE EXPECTED. The backend emit is fire-and-forget, so an event
      sent while this service is mid-deploy evaporates with no error. The
      backend therefore persists every pending deletion and re-sends it on each
      reconnect, with the SAME ``requestId``, until ``purgeAfter`` passes. The
      handler dedupes on ``requestId`` and is idempotent per workspace.
    - The deletion is REVOCABLE until it runs. A restore inside the grace
      window arrives as ordinary workspace traffic (created / sync / restore /
      transfer), which cancels the pending purge — without that, a workspace
      restored on day 2 would be silently erased on day 7.
    """

    workspaceId: str  # 24-hex MongoDB ObjectId; the only key needed to purge
    userId: str  # Case OWNER, always — never whoever pressed delete
    deletedAt: str  # ISO 8601 UTC
    purgeAfter: str  # ISO 8601 UTC — absolute; delete at or after this instant
    purgeAfterDays: Optional[int] = None  # Informational; purgeAfter wins
    reason: Optional[str] = None  # "user_deleted" | "admin_deleted"
    requestId: Optional[str] = None  # wd_<first8-of-workspaceId>_<epoch_ms>
    event: Optional[str] = None  # Always "workspace_deleted"

    model_config = ConfigDict(populate_by_name=True, extra="allow")


class WorkspaceTransferredPayload(BaseModel):
    """
    Schema for workspace_transferred event (Server → AI_Maverick).
    Workspace ownership moved from previousUserId to newUserId. Backend keeps
    all workspace data; AI only re-keys owner state and re-emits the features
    named in reEmitFeatures (currently ["drafting_assistant"], which must be
    rebuilt against the new owner's template library).
    evidenceFiles is the full active file set — informational only, the
    documents are already processed/vectorized.
    """

    workspaceId: str
    previousUserId: str
    newUserId: str
    newUser: Optional[TransferredUserInfo] = None
    title: Optional[str] = None
    workspaceRole: Optional[str] = None
    status: Optional[str] = None  # active | archived
    evidenceFiles: List[EvidenceFilePayload] = []
    reEmitFeatures: List[str] = []
    transferredAt: Optional[str] = None  # ISO timestamp

    class Config:
        populate_by_name = True


class AnalysisReportFeedbackPayload(BaseModel):
    """
    Payload for analysis_report_feedback event (App → Backend → AI service).
    User rejects an analysis report item (missingInfo or riskOrWeakness) as not relevant.
    """

    workspaceId: str
    userId: str
    workspaceRole: str
    section: Literal["missingInfo", "riskOrWeakness"]
    rejectedValue: str
    isRejected: bool = True
    timestamp: str  # ISO timestamp

    class Config:
        populate_by_name = True


class RejectionFeedbackItem(BaseModel):
    """Why one reject did or did not move the readiness score (AI → backend)."""

    section: Literal["missingInfo", "riskOrWeakness"]
    rejectedValue: str  # echoes AnalysisReportFeedbackPayload.rejectedValue
    isValidRejection: bool  # True when the reject removed an item; False if already removed
    scoreIncrease: int  # section weight (missingInfo 5, weakness 5, risk 3); 0 when stale
    reason: str  # one sentence for the lawyer; empty when none was produced


class RejectionFeedback(BaseModel):
    """``rejectionFeedback`` on the ``analysis_report`` payload, present only on
    the emit that answers ``analysis_report_feedback``. Additive and optional;
    never cached or replayed."""

    scoreChange: int  # applied; may be below the sum of scoreIncrease (caps)
    items: List[RejectionFeedbackItem]


class AddedMissingInformationPayload(BaseModel):
    """
    Payload for added_missing_information event (App → Backend → AI service).
    User manually supplies additional information to address previously-flagged
    missingInfo items. Free-form title + description (no specific item id).
    AI assesses relevance against the case; if related, the quality score is
    decreased and qualityScoreExplanation is regenerated.
    """

    workspaceId: str
    userId: str
    title: str
    description: str
    workspaceRole: Optional[str] = None
    timestamp: str  # ISO timestamp

    class Config:
        populate_by_name = True


class MissingInformationEditedBy(BaseModel):
    """Who edited the item (``missing_information_edited.editedBy``)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    userId: Optional[str] = Field(
        None, validation_alias=AliasChoices("userId", "user_id")
    )


class MissingInformationEditedPayload(BaseModel):
    """
    Payload for missing_information_edited (Server → AI service).
    A lawyer rewrote the wording of one Missing Information item. Only the text
    changes: no status change, no new fields. The backend emits nothing when the
    trimmed text is unchanged. ``userId`` is the case OWNER; ``editedBy`` is
    whoever typed the edit (a collaborator on a shared case).
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: Optional[str] = Field(
        None, validation_alias=AliasChoices("requestId", "request_id")
    )
    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: Optional[str] = Field(
        None, validation_alias=AliasChoices("userId", "user_id")
    )
    editedBy: Optional[MissingInformationEditedBy] = Field(
        None, validation_alias=AliasChoices("editedBy", "edited_by")
    )
    itemId: str = Field(..., validation_alias=AliasChoices("itemId", "item_id"))
    previousText: Optional[str] = Field(
        None, validation_alias=AliasChoices("previousText", "previous_text")
    )
    newText: str = Field(..., validation_alias=AliasChoices("newText", "new_text"))
    editedAt: Optional[str] = Field(
        None, validation_alias=AliasChoices("editedAt", "edited_at")
    )
    timestamp: Optional[str] = None


class ApplicableLawItemInRequest(BaseModel):
    """Law object inside applicable_law_relevance_request (Server → AI)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: Optional[str] = None
    act: str = Field(..., validation_alias=AliasChoices("act", "Act"))
    section: str = Field(..., validation_alias=AliasChoices("section", "Section"))
    title: Optional[str] = Field(None, validation_alias=AliasChoices("title", "Title"))
    description: Optional[str] = Field(
        None, validation_alias=AliasChoices("description", "Description")
    )
    userDescription: Optional[str] = Field(
        None,
        validation_alias=AliasChoices("userDescription", "user_description"),
    )


class ApplicableLawRelevanceRequestPayload(BaseModel):
    """
    Payload for applicable_law_relevance_request (Server → AI).
    Lawyer-selected law; AI returns applicability via applicable_law_relevance_response.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    requestId: Optional[str] = Field(
        None, validation_alias=AliasChoices("requestId", "request_id")
    )
    timestamp: Optional[str] = None
    law: ApplicableLawItemInRequest


class AnalysisDocxGenerateRequestPayload(BaseModel):
    """
    Payload for analysis_docx_generate_request (Server -> AI).
    AI performs text normalization and returns analysis_docx_generate_response.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: str
    workspaceId: str
    userId: Optional[str] = None
    trigger: Optional[str] = None
    contentHash: Optional[str] = None
    documentSource: Dict[str, Any]
    timestamp: Optional[str] = None


#: Largest draft text a draft_file_build_request may carry (characters). A
#: long pleading is a few hundred thousand; anything past this is refused as
#: ``invalid_request`` rather than rendered.
DRAFT_DOCX_BUILD_MAX_CONTENT_CHARS = 2_000_000


class DraftDocxBuildRequestPayload(BaseModel):
    """
    Payload for draft_file_build_request (Server -> AI, SIM-216).

    Build a Word file from draft text the backend already holds: "Rebuild Word
    file" (``purpose: rebuild``), and the first Word file of a draft saved
    before the AI produced one (``purpose: first_file``). ``content`` is
    Markdown, or HTML from the in-app editor. ``formatLayout`` is the SIM-217
    shape (letterhead images as 1-hour signed links), or null. Answered by
    ``draft_file_build_response``, always. ``title`` and ``content`` are case
    content: never logged.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: str = Field(min_length=1)
    purpose: Optional[str] = None  # "rebuild" | "first_file"; logged as an enum only
    workspaceId: str = Field(min_length=1)
    userId: str = Field(min_length=1)  # the case owner
    draftId: str = Field(min_length=1)
    content: str = Field(max_length=DRAFT_DOCX_BUILD_MAX_CONTENT_CHARS)
    format: Literal["markdown", "html"]
    formatLayout: Optional[Any] = None
    # Not in the backend's contract; read when present. Without a title the
    # standard layout is inferred from the draft's own first heading.
    title: Optional[str] = None
    templateId: Optional[str] = None
    templateVersion: Optional[int] = None
    templateScope: Optional[str] = None
    timestamp: Optional[str] = None

    @field_validator("requestId", "workspaceId", "userId", "draftId", mode="before")
    @classmethod
    def _strip_ids(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("format", mode="before")
    @classmethod
    def _lower_format(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value


class DraftDocxBuildResponsePayload(BaseModel):
    """
    Payload for draft_file_build_response (AI -> Server, SIM-216).

    ``errorCode`` only when ``status`` is ``error`` (a short code, never text
    or a URL); ``downloadUrl`` only when it is ``ok`` (a short-lived hand-off
    link under ``drafts/<workspaceId>/`` the backend copies at once).
    ``placeholderCount`` and ``metadata`` (the usual cost block, only when a
    model was called) are additive extras the backend may ignore.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: str
    workspaceId: Optional[str] = None
    draftId: Optional[str] = None
    status: Literal["ok", "error"]
    downloadUrl: Optional[str] = None
    errorCode: Optional[
        Literal[
            "invalid_request",
            "empty_content",
            "render_failed",
            "upload_failed",
            "timeout",
        ]
    ] = None
    placeholderCount: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None


#: Largest inline draft text one side of a draft_compare_request may carry
#: (characters; the validation cap on raw input). The compare cap after
#: conversion is ``settings.draft_compare_max_chars``.
DRAFT_COMPARE_MAX_INLINE_CHARS = DRAFT_DOCX_BUILD_MAX_CONTENT_CHARS


class DraftCompareSide(BaseModel):
    """
    One version in a draft_compare_request (SIM-229).

    Exactly one of ``url`` (a short-lived signed link to the stored .docx,
    with its ``sha256``) and ``content`` (inline Markdown, or HTML from the
    in-app editor). ``url`` is read once and never stored or logged raw;
    ``content`` is case content and never logged.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    version: int = Field(ge=0)
    url: Optional[str] = None
    sha256: Optional[str] = None
    content: Optional[str] = Field(default=None, max_length=DRAFT_COMPARE_MAX_INLINE_CHARS)
    format: Literal["markdown", "html"] = "markdown"

    @field_validator("version", mode="before")
    @classmethod
    def _no_bool_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("version must be an integer")
        return value

    @field_validator("url", "sha256", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("format", mode="before")
    @classmethod
    def _lower_format(cls, value: Any) -> Any:
        if value is None:
            return "markdown"
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _one_source(self) -> "DraftCompareSide":
        has_url = bool(self.url)
        has_content = self.content is not None
        if has_url == has_content:
            raise ValueError("exactly one of url and content is required")
        if has_url and not self.sha256:
            raise ValueError("sha256 is required with url")
        return self

    @property
    def source(self) -> str:
        """``url`` or ``inline``; safe to log."""
        return "url" if self.url else "inline"


class DraftCompareRequestPayload(BaseModel):
    """
    Payload for draft_compare_request (Server -> AI, SIM-229).

    Compare two saved versions of a draft: ``left`` is the older/base
    version, ``right`` the newer. ``summarize`` (default true) asks for the AI
    summary of the changes. Answered by ``draft_compare_response``, always.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: str = Field(min_length=1)
    workspaceId: str = Field(min_length=1)
    userId: str = Field(min_length=1)  # the case owner
    draftId: str = Field(min_length=1)
    left: DraftCompareSide
    right: DraftCompareSide
    summarize: bool = True
    timestamp: Optional[str] = None

    @field_validator("requestId", "workspaceId", "userId", "draftId", mode="before")
    @classmethod
    def _strip_ids(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class CompareSpan(BaseModel):
    """A run of words in a changed block: ``equal``/``delete`` on the left,
    ``equal``/``insert`` on the right."""

    text: str
    op: Literal["equal", "delete", "insert"]


class CompareBlock(BaseModel):
    """One aligned block of a draft comparison (SIM-229)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    kind: Literal["equal", "changed", "inserted", "deleted"]
    blockType: Literal["heading", "para", "bullet", "number", "table"]
    level: Optional[int] = None
    leftMarker: Optional[str] = None
    rightMarker: Optional[str] = None
    left: Optional[str] = None
    right: Optional[str] = None
    leftSpans: Optional[List[CompareSpan]] = None
    rightSpans: Optional[List[CompareSpan]] = None


class CompareStats(BaseModel):
    """Counts for a draft comparison (SIM-229)."""

    insertedBlocks: int = 0
    deletedBlocks: int = 0
    changedBlocks: int = 0
    unchangedBlocks: int = 0
    insertedWords: int = 0
    deletedWords: int = 0


class CompareMaterialChange(BaseModel):
    """One legally material change named by the summary; cites ``blocks``."""

    blockIndex: int
    category: Literal[
        "parties", "amounts", "dates", "reliefs", "clause_added", "clause_removed", "other"
    ]
    description: str


class CompareSummary(BaseModel):
    """The AI summary of a comparison (validated; adds no facts)."""

    overview: str = ""
    materialChanges: List[CompareMaterialChange] = Field(default_factory=list)


class DraftCompareResponsePayload(BaseModel):
    """
    Payload for draft_compare_response (AI -> Server, SIM-229).

    ``errorCode`` / ``errorSide`` only when ``status`` is ``error`` (short
    codes, never text or a URL). ``blocks``, ``stats`` and ``summaryStatus``
    only when it is ``ok``; ``summary`` when ``summaryStatus`` is ``ok`` or
    ``partial``. ``metadata`` (the usual cost block) only when a model was
    called.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: str
    workspaceId: Optional[str] = None
    draftId: Optional[str] = None
    status: Literal["ok", "error"]
    errorCode: Optional[
        Literal[
            "invalid_request",
            "base_unreadable",
            "digest_mismatch",
            "too_large",
            "timeout",
            "compare_failed",
        ]
    ] = None
    errorSide: Optional[Literal["left", "right"]] = None
    leftVersion: Optional[int] = None
    rightVersion: Optional[int] = None
    blocks: Optional[List[CompareBlock]] = None
    stats: Optional[CompareStats] = None
    summaryStatus: Optional[
        Literal["ok", "partial", "failed", "no_changes", "not_requested", "disabled"]
    ] = None
    summary: Optional[CompareSummary] = None
    metadata: Optional[Dict[str, Any]] = None


class ConversationHistoryItem(BaseModel):
    """Schema for conversation history item."""

    role: Literal["USER", "AI"]
    content: str


class ChatAttachmentPayload(BaseModel):
    """Schema for document attached to a chat message (intelligence chat upload)."""

    url: str
    fileName: Optional[str] = None
    mimeType: Optional[str] = None

    class Config:
        populate_by_name = True
        extra = "ignore"


class ChatAskedBy(BaseModel):
    """
    Who typed a chat message, when that is not the case owner.

    Present on ``user_message_request`` ONLY for a shared workspace where a
    collaborator asked the question. The payload's ``userId`` is unchanged (it
    remains the OWNER), so this is purely additive: it drives attribution in
    the reply and the read-only gate for ``view`` collaborators.
    """

    userId: str
    name: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class LatestDraftVersion(BaseModel):
    """
    ``user_message_request.latestVersion`` (SIM-219): the backend's latest
    stored .docx of the draft being revised.

    ``url`` is a 15-minute signed link, read once and never stored or logged
    raw. ``openChanges`` is the backend's own open-changes flag (SIM-215); it
    is read loosely (bool, count or list) because only "any open" matters.
    ``sha256`` is the file's digest, checked against the downloaded bytes.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    version: Optional[int] = None
    url: Optional[str] = None
    expiresAt: Optional[str] = None
    openChanges: Optional[Any] = None
    sha256: Optional[str] = None

    @field_validator("version", mode="before")
    @classmethod
    def _int_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            return None
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return value if isinstance(value, int) else None

    @field_validator("expiresAt", mode="before")
    @classmethod
    def _str_expiry(cls, value: Any) -> Any:
        return None if value is None else str(value)

    @property
    def has_open_changes(self) -> bool:
        """True when the backend says the version has open changes."""
        value = self.openChanges
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value > 0
        if isinstance(value, (list, tuple, dict)):
            return len(value) > 0
        if isinstance(value, str):
            return value.strip().lower() in ("true", "yes", "1")
        return False


class AdvocatePayload(BaseModel):
    """SIM-237: one advocate from the firm's advocate directory.

    Rides on ``user_message_request`` (``DRAFTING_ASSISTANT`` only) as an
    entry of ``advocatesOnRecord`` / ``advocateDirectory`` or as
    ``assistingAdvocate``. Personal data: never logged, never stored by the AI
    service outside the draft. Values are read loosely (a number becomes a
    string, anything else is dropped); the drafting agent validates and caps
    them again (``app.processing.advocate_fill.context_from_request``).
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    advocateId: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("advocateId", "advocate_id")
    )
    name: Optional[str] = None
    enrolmentNumber: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "enrolmentNumber", "enrollmentNumber", "enrolment_number", "enrollment_number"
        ),
    )
    barCouncilState: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("barCouncilState", "bar_council_state")
    )
    designation: Optional[str] = None
    mobile: Optional[str] = None
    email: Optional[str] = None
    chamberAddress: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("chamberAddress", "chamber_address")
    )

    @field_validator(
        "advocateId", "name", "enrolmentNumber", "barCouncilState", "designation",
        "mobile", "email", "chamberAddress", mode="before",
    )
    @classmethod
    def _loose_str(cls, value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return str(value)
        return value if isinstance(value, str) else None


def _advocate_entries(value: Any) -> Any:
    """A list of advocate objects; anything else (or a bad entry) is dropped,
    so one malformed entry never fails the whole user_message_request."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        return None
    return [v for v in value if isinstance(v, (dict, AdvocatePayload))]


class UserMessageRequestPayload(BaseModel):
    """
    Schema for user_message_request event (Server → AI_Maverick).
    User message forwarded to AI service in ai_service room.

    Note: Backend sends 'content' field, not 'message'.
    When user uploads a document in chat, attachment has url, fileName, mimeType.

    For DRAFTING_ASSISTANT chats, additional optional fields identify the draft
    session and (on the kick-off turn) the template/suggestion the lawyer picked.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    content: str  # User message content (backend sends 'content', not 'message')
    chat_type: str = Field(validation_alias=AliasChoices("chat_type", "chatType"))
    conversation_history: List[ConversationHistoryItem] = []
    workspaceId: Optional[str] = None
    userId: Optional[str] = None
    chatId: Optional[str] = None
    timestamp: str  # ISO timestamp
    attachment: Optional[ChatAttachmentPayload] = (
        None  # Document uploaded with this message (e.g. ANALYSIS_REPORT chat)
    )
    askedBy: Optional[ChatAskedBy] = Field(
        default=None,
        validation_alias=AliasChoices("askedBy", "asked_by"),
    )  # Set only when a shared-workspace collaborator (not the owner) asked.

    # Drafting Assistant fields. Optional; present on the kick-off turn when
    # the lawyer starts a draft from a template / suggestion / blank.
    actionableId: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("actionableId", "actionable_id"),
    )  # One per draft session; AI caches state keyed by this.
    source: Optional[str] = None  # "template" | "suggestedDraft" | "blank"
    suggestedDraftId: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("suggestedDraftId", "suggested_draft_id"),
    )
    suggestionTitle: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("suggestionTitle", "suggestion_title"),
    )  # Echo of the clicked suggestion's title — drives template matching.
    suggestionDescription: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "suggestionDescription", "suggestion_description"
        ),
    )  # Echo of the clicked suggestion's description — extra signal for matching.
    templateId: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("templateId", "template_id"),
    )
    templateUrl: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("templateUrl", "template_url"),
    )  # Lazy-fetch fallback when AI's template cache is cold.
    templateOriginalName: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("templateOriginalName", "template_original_name"),
    )
    templateMimeType: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("templateMimeType", "template_mime_type"),
    )
    # Global Template Library (SIM-173): "global" for a global template (absent
    # on drafts from a lawyer's own template), and the version the draft
    # started from. A draft started on v3 keeps getting v3.
    templateScope: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("templateScope", "template_scope"),
    )
    templateVersion: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("templateVersion", "template_version"),
    )
    draftMode: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("draftMode", "draft_mode"),
    )
    # The lawyer's chosen court / letterhead format ({id, name, type,
    # formatting}). Applied to the draft's Word file (SIM-217,
    # app/processing/draft_format.py). Kept opaque: the formatter reads only
    # the keys it knows and reports the rest.
    formatLayout: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices("formatLayout", "format_layout"),
    )
    # SIM-219: revise the backend's latest stored version, not the AI's own
    # copy. `draftId` is echoed in draftDocument.draftId. The backend sends
    # `latestVersion` {version, url, expiresAt, openChanges, sha256}: `url` is
    # a 15-minute link to that version's .docx, read once and never stored.
    # `baseDocumentUrl` / `baseVersion` are the earlier proposed names, still
    # read when `latestVersion` is absent. Without either a turn behaves as
    # before.
    draftId: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("draftId", "draft_id"),
    )
    latestVersion: Optional[LatestDraftVersion] = Field(
        default=None,
        validation_alias=AliasChoices("latestVersion", "latest_version"),
    )
    baseVersion: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("baseVersion", "base_version"),
    )
    baseDocumentUrl: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("baseDocumentUrl", "base_document_url"),
    )
    # Backend draft-origin record; only `draftOrigin.formatLayout` is read, as
    # a fallback when the top-level `formatLayout` is absent. Opaque.
    draftOrigin: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices("draftOrigin", "draft_origin"),
    )
    # SIM-237 (additive, DRAFTING_ASSISTANT only): the case's ordered advocates
    # on record (entry 1 is the main lawyer; same list for every asker), the
    # owner's firm directory (sent only while the case has no list), and the
    # sender's own linked directory entry (junior slots only). Personal data:
    # never logged or copied into case_context.
    advocatesOnRecord: Optional[List[AdvocatePayload]] = Field(
        default=None,
        validation_alias=AliasChoices("advocatesOnRecord", "advocates_on_record"),
    )
    advocateDirectory: Optional[List[AdvocatePayload]] = Field(
        default=None,
        validation_alias=AliasChoices("advocateDirectory", "advocate_directory"),
    )
    assistingAdvocate: Optional[AdvocatePayload] = Field(
        default=None,
        validation_alias=AliasChoices("assistingAdvocate", "assisting_advocate"),
    )

    @field_validator("advocatesOnRecord", "advocateDirectory", mode="before")
    @classmethod
    def _advocate_lists(cls, value: Any) -> Any:
        return _advocate_entries(value)

    @field_validator("assistingAdvocate", mode="before")
    @classmethod
    def _assisting_advocate(cls, value: Any) -> Any:
        return value if isinstance(value, (dict, AdvocatePayload)) else None


# ============================================================================
# Drafting Assistant — Global Template Library (Server → AI)
# ============================================================================


class TemplateBlueprintVariable(BaseModel):
    """One interactive-variable inside a template's drafting blueprint.

    May arrive fully specified (AI-proposed or echoed back after approval) or
    as a near-empty row the lawyer typed in the dashboard (only `label` set) —
    the drafting agent enriches name-only rows on the AI side.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: Optional[str] = None
    label: Optional[str] = None
    question: Optional[str] = None
    kind: Optional[str] = None
    fillFromCase: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("fillFromCase", "fill_from_case"),
    )
    required: Optional[bool] = None


class TemplateBlueprint(BaseModel):
    """The lawyer-approved (or AI-proposed) drafting blueprint for a template.

    Mirrors the dashboard's *AI Drafting Blueprint & Variables Approval*
    screen: persona/filing context, tone, structure style, draft depth, the
    legal-guardrails level, and the interactive-variable registry.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    context: Optional[str] = None
    tone: Optional[str] = None
    structure: Optional[str] = None
    depth: Optional[str] = None
    legalGuardrails: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("legalGuardrails", "legal_guardrails"),
    )
    variables: List[TemplateBlueprintVariable] = []

    @field_validator("variables", mode="before")
    @classmethod
    def _coerce_string_variables(cls, v: Any) -> Any:
        """Accept variables sent as plain strings (old backend format).

        Converts each bare string into {'label': <string>} so downstream
        code always gets TemplateBlueprintVariable objects regardless of
        which backend version emitted the payload."""
        if not isinstance(v, list):
            return v
        coerced = []
        for item in v:
            if isinstance(item, str):
                coerced.append({"label": item.strip()})
            else:
                coerced.append(item)
        return coerced


class TemplateFormatting(BaseModel):
    """The `formatting` blob attached to a global template item.

    `page`, `letterhead`, and `court` are free-form layout blobs used at DOCX
    export (kept as opaque dicts). `blueprint` is the drafting config the AI
    consumes for kickoff + render.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    page: Optional[Dict[str, Any]] = None
    letterhead: Optional[Dict[str, Any]] = None
    court: Optional[Dict[str, Any]] = None
    blueprint: Optional[TemplateBlueprint] = None


class GlobalTemplateItem(BaseModel):
    """
    One Global Template Library entry (SIM-58 / SIM-173), as carried by
    ``global_template_sync`` and ``global_template_sync_response``.

    A ``retired`` item may carry only id, version, name, category and kind.
    Presets (``kind="preset"``) have no file fields.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    version: int
    name: Optional[str] = None
    originalName: Optional[str] = None  # file name with its extension
    category: Optional[str] = None
    kind: Optional[str] = None  # "file" | "preset"
    extension: Optional[str] = None
    mimeType: Optional[str] = None
    size: Optional[int] = None
    fileHash: Optional[str] = None
    fileUrl: Optional[str] = None  # signed, ~1 hour; cache content, never the URL
    formatting: Optional[TemplateFormatting] = None
    draftCategory: Optional[str] = None


class GlobalTemplateSyncPayload(BaseModel):
    """
    Schema for the global_template_sync event (Server → AI_Maverick).

    Sent once for the whole platform (no ``userId``) when an admin publishes,
    retires or deletes a global template.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    action: Literal["published", "retired", "deleted"]
    templates: List[GlobalTemplateItem] = []
    timestamp: Optional[str] = None


class GlobalTemplateSyncResponsePayload(BaseModel):
    """
    Schema for the global_template_sync_response event (Server → AI_Maverick).

    The reply to ``request_global_template_sync``: every published global
    template. A full replace, never a delta; ``templates=[]`` means nothing is
    published yet. ``requestId`` is always echoed, even on an empty list.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("requestId", "request_id"),
    )
    count: Optional[int] = None  # === len(templates)
    templates: List[GlobalTemplateItem] = []
    timestamp: Optional[str] = None


# ============================================================================
# Knowledge base — the shared reference shelf (Server → AI)
# ============================================================================


class KnowledgeBaseDocument(BaseModel):
    """
    One knowledge-base document, as carried by ``kb_document_added`` and in
    ``kb_sync.documents``. Platform-wide: no ``userId`` or ``workspaceId``.

    ``fileUrl`` is a signed link valid for about 15 minutes; it is fetched once
    and never stored. ``title`` is admin-written and is what a citation shows.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    documentId: str = Field(min_length=1)
    title: str = ""
    category: str = "other"  # judgment | statute | court_format | precedent | other
    description: Optional[str] = None  # absent when the admin wrote none
    fileUrl: str = Field(min_length=1)
    mimeType: Optional[str] = None
    sizeBytes: Optional[int] = None
    uploadedAt: Optional[str] = None


class KnowledgeBaseDocumentAddedPayload(KnowledgeBaseDocument):
    """``kb_document_added``: index this document; the same id replaces it."""

    requestId: Optional[str] = None  # kba_<id8>_<epochMs>, stable for de-duplication


class KnowledgeBaseDocumentDeletedPayload(BaseModel):
    """``kb_document_deleted``: erase everything held for ``documentId`` now."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    documentId: str = Field(min_length=1)
    deletedAt: Optional[str] = None
    requestId: Optional[str] = None


class KnowledgeBaseSyncPayload(BaseModel):
    """
    ``kb_sync``: the complete current shelf, sent on every connect. A full
    replace, never a delta — ``documents: []`` means the shelf is empty.

    Items stay raw dicts here and are validated one by one, so a single bad
    item is skipped (and kept, if held) instead of rejecting the whole shelf.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    documents: List[Dict[str, Any]]
    syncedAt: Optional[str] = None
    requestId: Optional[str] = None


# ============================================================================
# AI Response Schemas (AI → Server)
# ============================================================================


class AIResponseMetadata(BaseModel):
    """
    Metadata for AI response.
    Per backend documentation for ai_response event.
    """

    messageId: Optional[str] = None  # Optional message identifier
    aiModel: Optional[str] = None  # AI model name (e.g., "gemini-pro")
    tokensUsed: Optional[int] = None  # Total tokens for THIS response (input+output)
    responseTime: Optional[float] = None  # Response time in milliseconds
    error: Optional[str] = None  # Error message if any

    # --- Per-response token usage & cost (this response only) ---
    # Thinking tokens are folded into outputTokens (Gemini bills them as output).
    # Prices are USD, computed from the active model's rate (app/ai/pricing.py).
    inputTokens: Optional[int] = None
    outputTokens: Optional[int] = None
    totalTokens: Optional[int] = None
    inputPrice: Optional[float] = None
    outputPrice: Optional[float] = None
    # FULL cost of this response: inputPrice + outputPrice + servicePrice.
    price: Optional[float] = None

    # --- Per-response paid NON-LLM usage & cost (this response only) ---
    # The pipeline spends money outside Gemini generation. Each source reports its
    # billable quantity and its USD cost; ``servicePrice`` is their sum and is
    # already included in ``price`` above. Rates: app/ai/pricing.py (env-overridable).
    # Free tiers are monthly + account-wide so they are NOT modelled — these are
    # upper bounds. ``embedTokens`` is an estimate (~4 chars/token).
    ocrUnits: Optional[int] = None  # Vision units: 1 per image, 1 per OCR'd PDF page
    ocrPrice: Optional[float] = None
    sttSeconds: Optional[float] = None  # Speech-to-Text billed audio seconds
    sttPrice: Optional[float] = None
    searchQueries: Optional[int] = None  # Vertex AI Search queries
    searchPrice: Optional[float] = None
    groundingRequests: Optional[int] = None  # Google Search grounding requests
    groundingPrice: Optional[float] = None
    embedTokens: Optional[int] = None  # embedding input tokens (estimated)
    embedPrice: Optional[float] = None
    servicePrice: Optional[float] = None  # sum of the five prices above

    # --- Cumulative per-workspace totals (incremented on every response) ---
    totalInputTokens: Optional[int] = None
    totalOutputTokens: Optional[int] = None
    totalInputPrice: Optional[float] = None
    totalOutputPrice: Optional[float] = None
    # Running total cost for the workspace: LLM tokens AND paid non-LLM APIs
    # (== totalInputPrice + totalOutputPrice + totalServicePrice).
    totalPrice: Optional[float] = None

    # --- Cumulative per-workspace paid NON-LLM totals ---
    totalOcrUnits: Optional[int] = None
    totalOcrPrice: Optional[float] = None
    totalSttSeconds: Optional[float] = None
    totalSttPrice: Optional[float] = None
    totalSearchQueries: Optional[int] = None
    totalSearchPrice: Optional[float] = None
    totalGroundingRequests: Optional[int] = None
    totalGroundingPrice: Optional[float] = None
    totalEmbedTokens: Optional[int] = None
    totalEmbedPrice: Optional[float] = None
    totalServicePrice: Optional[float] = None  # included in totalPrice above

    # Additional fields for internal use (not in backend spec)
    confidence: Optional[str] = None
    detectedIntent: Optional[str] = None

    class Config:
        populate_by_name = True


class DraftOpenQuestion(BaseModel):
    """One open question the drafting agent still needs answered."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    label: str


class DraftDocumentPayload(BaseModel):
    """
    Final (or revised) draft delivered by the drafting agent.
    `content` is the full draft as a Markdown string — frontend renders it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    title: str
    format: Literal["markdown"] = "markdown"
    content: str
    version: int = 1
    sourceTemplateId: Optional[str] = None
    sourceTemplateName: Optional[str] = None
    sourceType: Optional[str] = None  # "template" | "suggestedDraft" | "blank"
    wordCount: Optional[int] = None
    # Public HTTPS URL to the generated .docx blob uploaded to GCS.
    # Absent when DOCX generation or upload failed — markdown still ships.
    downloadUrl: Optional[str] = None
    # SIM-202 (additive). "ready" when downloadUrl carries the AI-built Word
    # file (serve it as-is), "failed" when no file could be produced.
    docxStatus: Optional[Literal["ready", "failed"]] = None
    # Distinct <Label> fill-ins still left in the draft for the lawyer.
    placeholderCount: Optional[int] = None
    # SIM-219 (additive). Echo of the request's draftId, and the backend
    # version this draft was built from (absent for a first draft).
    draftId: Optional[str] = None
    baseVersion: Optional[int] = None
    # SIM-220 (additive). True when downloadUrl is the lawyer's own file with
    # the AI's edits as Word tracked changes; absent for a clean file.
    trackedChanges: Optional[bool] = None


class DraftRefusal(BaseModel):
    """SIM-219: sent instead of ``draftDocument`` when the AI would not revise
    the backend's latest version. No model was called for the turn.

    ``open_changes``: the file has tracked changes or comments (counts given).
    ``base_unreadable``: the link failed, expired, or is not a valid .docx.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    code: Literal["open_changes", "base_unreadable"]
    trackedChanges: Optional[int] = None
    comments: Optional[int] = None


class DraftReviewSuggestion(BaseModel):
    """SIM-230: one item of ``draftReview``: something still needed in the draft.

    ``applyInstruction`` is sent back by the frontend as the next chat
    message; the existing revision path applies it. Absent for a ``view``
    collaborator. ``source`` is ``check`` (free check) or ``ai``.

    SIM-238 widens ``citation`` (no shape change): besides the low
    correspondence item, it carries the citation check's items (judgment not
    found or misnamed, section not in the act, repealed or superseded act;
    high, medium or low; the grouped "could not be checked" item has no
    ``applyInstruction``).
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    category: Literal[
        "placeholder", "missing_section", "missing_field", "citation", "totals",
        "standard_part", "legal_requisite", "missing_fact", "annexure",
        "consistency", "formatting", "unsourced_fact",
    ]
    severity: Literal["high", "medium", "low"]
    title: str = Field(..., max_length=120)
    detail: str = Field(..., max_length=600)
    location: Optional[str] = Field(default=None, max_length=120)
    applyInstruction: Optional[str] = Field(default=None, max_length=400)
    source: Literal["check", "ai"]


class DraftReview(BaseModel):
    """SIM-230 (additive): review of the draft version on ``draftDocument``.

    ``status`` is ``complete`` when the AI review ran, ``partial`` when only
    the free checks did. ``score`` (0-100) is computed in code from the
    suggestions: 100 minus 15 per high, 7 per medium, 3 per low item.

    ``inDocument`` (SIM-234, additive): ``true`` only when the Word file
    behind ``draftDocument.downloadUrl`` carries these suggestions as
    comments by "SimplerToday AI"; absent otherwise. The frontend then shows
    a one-line pointer to the editor instead of the card.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    version: int
    status: Literal["complete", "partial"]
    score: int = Field(..., ge=0, le=100)
    suggestions: List[DraftReviewSuggestion] = Field(default_factory=list)
    inDocument: Optional[bool] = None


class Citation(BaseModel):
    """
    One source behind a chat answer, matching an inline ``[index]`` marker.

    ``type`` is ``document`` (an uploaded annexure: ``documentId``,
    ``annexure``, ``fileName``, ``page``/``pageEnd``, ``timestamp`` for audio,
    and a verbatim ``quote``), ``case_law`` or ``statute`` (``title`` and
    ``url``). Every citation has been checked against the evidence that was
    actually in the prompt — see app/rag/citations.py.

    Spreadsheet sources add ``sheet`` and ``rowStart``/``rowEnd`` (the exact
    row of the quote). ``computed: true`` marks a figure the system calculated
    over every row of that sheet (app/rag/table_query.py); its ``quote`` states
    the calculation. All four are optional and additive.

    ``knowledge_base`` is a passage of the shared reference shelf (the
    ``kb_*`` events): ``documentId`` is the knowledge-base id, ``title`` the
    admin-written name to show, ``category`` the shelf category, plus
    ``page``/``pageEnd`` and a verbatim ``quote``. It is never one of the
    case's documents, so it has no ``annexure`` or ``fileName``.
    """

    index: int
    type: Literal["document", "case_law", "statute", "web", "knowledge_base"]
    category: Optional[str] = None
    documentId: Optional[str] = None
    annexure: Optional[int] = None
    fileName: Optional[str] = None
    page: Optional[int] = None
    pageEnd: Optional[int] = None
    timestamp: Optional[str] = None
    heading: Optional[str] = None
    quote: Optional[str] = None
    url: Optional[str] = None
    title: Optional[str] = None
    sheet: Optional[str] = None
    rowStart: Optional[int] = None
    rowEnd: Optional[int] = None
    computed: Optional[bool] = None

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class DraftFactSource(BaseModel):
    """SIM-239 (additive): one date or amount occurrence of ``draftDocument``.

    ``text`` is ``draftDocument.content[start:end]`` (offsets in Unicode code
    points; equal to JS UTF-16 offsets for English drafts). ``value`` is the
    normalised fact: ISO ``YYYY-MM-DD``, or a decimal rupee string
    (``"500000"``, ``"1250.50"``). ``status``: ``found`` (``source`` names the
    case document, page or sheet/row or audio timestamp, and a verbatim
    quote), ``provided`` (the lawyer gave it in the drafting chat) or
    ``not_found``. Matched in code; no model call.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    kind: Literal["date", "amount"]
    text: str = Field(..., max_length=80)
    start: int = Field(..., ge=0)
    end: int = Field(..., ge=0)
    value: str
    status: Literal["found", "provided", "not_found"]
    source: Optional[Citation] = None


class AIResponsePayload(BaseModel):
    """
    Schema for ai_response event (AI_Maverick → Server).
    AI service sends response back to server.
    suggestionChips: optional follow-up prompts (clickable chips) - when user clicks, that text is sent as next message.

    For DRAFTING_ASSISTANT chats, additional fields carry draft-flow state:
      - draftStatus: analyzing | gathering_info | ready | revising
      - openQuestions: slots the AI still needs the lawyer to fill
      - draftDocument: final Markdown draft (populated only when status="ready")
      - actionableId: echoes the draft session key from the request
    """

    chatId: str
    workspaceId: str
    userId: str
    content: str
    metadata: Optional[AIResponseMetadata] = None
    suggestionChips: Optional[List[str]] = (
        None  # 3-4 contextual, role-based prompts for next turn
    )
    # Sources behind the answer, one per inline [n] marker in `content`.
    # Additive: absent/empty when the answer cites nothing.
    citations: Optional[List[Citation]] = None

    # Drafting Assistant fields (omitted for other chat types).
    actionableId: Optional[str] = None
    chat_type: Optional[str] = None
    isDraft: Optional[bool] = (
        None  # True only on the turn that just delivered a draft body inline.
    )
    draftStatus: Optional[
        Literal["analyzing", "gathering_info", "ready", "revising"]
    ] = None
    openQuestions: Optional[List[DraftOpenQuestion]] = None
    draftDocument: Optional[DraftDocumentPayload] = None
    # SIM-219: present instead of draftDocument when a revision was refused.
    draftRefusal: Optional[DraftRefusal] = None
    # SIM-230 (additive): review of draftDocument's version. Absent when the
    # feature is off, without draftDocument, and on a draftRefusal turn.
    draftReview: Optional[DraftReview] = None
    # SIM-239 (additive): one entry per date/amount occurrence of
    # draftDocument's version. Absent when the feature is off, without
    # draftDocument, on a draftRefusal, for a non-English draft, without
    # stored evidence, on a timeout or error; [] when the draft states none.
    draftSources: Optional[List[DraftFactSource]] = None
    # SIM-237 (additive): the directory ids the lawyer picked in chat for
    # "Which advocate(s) should appear on this draft?", in the order given.
    # Only on the turn the pick was mapped, and only when the asker may edit
    # the case. The backend saves it as the case's list only if none is set.
    advocatesOnRecordSelected: Optional[List[str]] = None

    class Config:
        populate_by_name = True


# ============================================================================
# Drafting Assistant — suggestions payload (AI → Server via document_feature_response)
# ============================================================================


class MatchItem(BaseModel):
    """
    One library draft matched to a suggested draft.

    A suggestion can match MULTIPLE library drafts of the same document type
    (e.g. two uploaded Legal Notices). Each match carries its own
    ``matchPercent`` so the frontend can render a "N DRAFTS FOUND" badge and a
    selection modal listing every matching draft with a "% Match" badge, and
    pass the chosen ``templateId`` straight through on click.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    templateId: str
    templateName: Optional[str] = None
    category: Optional[str] = None  # library category, e.g. "Document Draft"
    matchPercent: Optional[int] = None  # 0-100, this draft's fit to the case


class DraftingSuggestionItem(BaseModel):
    """
    One suggested draft in the proactive Drafting Assistant panel.

    Emitted inside document_feature_response payload.suggestedDrafts[].

    ``matches`` lists every library draft that matches this suggestion (same
    document type), sorted by ``matchPercent`` desc. It is ``[]`` for AI-only
    suggestions with no library match. The frontend renders a "DRAFT AVAILABLE"
    badge for a single match and "N DRAFTS FOUND" + a pick-one modal when
    len > 1, and passes the chosen ``templateId`` straight through on click.

    Note: the drafting agent works with a richer internal card shape
    (``matchedDrafts`` / ``matchScore`` plus mirrored top-level template
    fields); it is serialized to this wire shape at the emit boundary via
    ``event_utils.drafting_payload_to_wire``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    title: str
    relevance: Literal["High", "Medium", "Low"] = "Medium"
    description: Optional[str] = None  # one-line summary, <= 160 chars
    matches: List["MatchItem"] = []


class DraftingSuggestionsPayload(BaseModel):
    """Inner `payload` shape for featureType=drafting_assistant."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    suggestedDrafts: List[DraftingSuggestionItem] = []


class CaseLawItem(BaseModel):
    """
    One relevant case-law precedent in the Case Laws panel.

    Emitted inside document_feature_response payload.caseLaws[] under
    featureType="case_laws". Every item is source-backed: ``sourceUrl`` always
    points to the real judgment/source the citation was drawn from (Indian
    Kanoon, Vertex AI Search, or a Google-Search-grounded web result). Items
    without a verifiable source are dropped before emit, so ``verified`` is
    True for everything that reaches the client.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # --- Identity (from the judgment / source) ---
    id: str
    title: str  # e.g. "Arnesh Kumar v. State of Bihar"
    citation: Optional[str] = None  # primary citation, e.g. "(2014) 8 SCC 273"
    equivalentCitation: Optional[str] = None  # e.g. "AIR 2014 SC 2756"
    court: Optional[str] = None  # e.g. "Supreme Court of India"
    bench: List[str] = []  # judges, when stated in the judgment
    date: Optional[str] = None  # decision date (ISO or "18 July 2006")

    # --- Precedential weight (derived deterministically from the court) ---
    bindingStrength: Optional[str] = (
        None  # "Binding" | "Highly Persuasive" | "Persuasive"
    )
    bindingStars: Optional[int] = None  # 1-5, for a quick visual weight badge

    # --- Substance of the judgment (extracted from the real judgment text) ---
    areaOfLaw: List[str] = []  # e.g. ["Consumer Protection", "Warranty"]
    legalIssues: List[str] = []  # the questions the judgment answered
    materialFacts: List[str] = []  # 3-5 legally relevant facts
    ratio: Optional[str] = None  # ratio decidendi — the binding legal principle
    holding: Optional[str] = None  # the outcome / disposition
    relief: List[str] = []  # e.g. ["Refund", "Replacement", "Compensation"]

    # --- AI value-add: how this precedent maps to the user's matter ---
    summary: str  # one-line holding + relevance (kept for back-compat)
    relevance: Literal["High", "Medium", "Low"] = "Medium"
    matchedFacts: List[str] = []  # facts shared with the user's case
    applicabilityReason: Optional[str] = None  # why it applies to THIS matter
    distinguishing: List[str] = []  # ways the precedent can be distinguished
    adverseImpact: Optional[str] = None  # how it may weaken the user's position
    confidence: Optional[int] = None  # 0-100, AI confidence in the match

    # --- Provenance & status ---
    sourceUrl: str  # real URL the case was retrieved from / verified against
    sourceName: Optional[str] = None  # "Indian Kanoon" | "Web (Google Search)" | ...
    # Backend/FE contract fields for the clickable source link; mirror
    # sourceUrl/sourceName. Kept alongside them for back-compat.
    referenceUrl: Optional[str] = None  # e.g. "https://indiankanoon.org/doc/123456/"
    referenceName: Optional[str] = None  # e.g. "Full judgment (Indian Kanoon)"
    # Good-law status is NOT asserted unless there is real evidence; default is an
    # honest "not verified" so a lawyer confirms on SCC Online / Manupatra.
    legalStatus: str = "Not independently verified"
    verified: bool = True


class CaseLawsPayload(BaseModel):
    """Inner `payload` shape for featureType=case_laws."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    caseLaws: List[CaseLawItem] = []


class AddCaseLawRequest(BaseModel):
    """
    Payload for add_case_law event (App → Backend → AI service).

    User manually adds a precedent via the "Add Case Law" button by supplying
    ANY one of: a citation, a source URL, or free-text description. The AI
    resolves/verifies a real source, assesses relevance to the case, and
    appends the case (re-emitting featureType=case_laws). If no real source can
    be resolved, the cached panel is re-emitted unchanged.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    workspaceRole: Optional[str] = Field(
        None, validation_alias=AliasChoices("workspaceRole", "workspace_role")
    )
    citation: Optional[str] = None
    url: Optional[str] = None
    text: Optional[str] = None
    timestamp: Optional[str] = None


class CaseLawDocumentRequest(BaseModel):
    """
    Payload for case_law_document_request (Server → AI).

    Emitted to the ai_service room right after a lawyer's file is stored in GCS.
    The AI fetches ``documentUrl``, decides whether the document is a case law,
    and replies with case_law_document_response echoing the same ``requestId``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: Optional[str] = Field(
        None, validation_alias=AliasChoices("requestId", "request_id")
    )
    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    documentUrl: str = Field(
        ..., validation_alias=AliasChoices("documentUrl", "document_url")
    )
    documentName: Optional[str] = Field(
        None, validation_alias=AliasChoices("documentName", "document_name")
    )
    mimeType: Optional[str] = Field(
        None, validation_alias=AliasChoices("mimeType", "mime_type")
    )
    workspaceRole: Optional[str] = Field(
        None, validation_alias=AliasChoices("workspaceRole", "workspace_role")
    )
    timestamp: Optional[str] = None


class UploadedCaseLaw(BaseModel):
    """Minimal case-law item returned in case_law_document_response.caseLaw."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    citation: Optional[str] = None
    court: Optional[str] = None
    summary: Optional[str] = None
    relevance: Literal["High", "Medium", "Low"] = "Medium"
    referenceUrl: Optional[str] = None  # e.g. "https://indiankanoon.org/doc/123456/"
    referenceName: Optional[str] = None  # e.g. "Full judgment (Indian Kanoon)"


class CaseLawDocumentResponse(BaseModel):
    """
    Payload for case_law_document_response (AI → Server).

    Echoes ``requestId``/``workspaceId``/``userId``. On acceptance ``caseLaw`` is
    populated; on rejection ``rejectionReason`` explains why the uploaded
    document is not a case law.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    requestId: Optional[str] = None
    workspaceId: str
    userId: str
    accepted: bool
    caseLaw: Optional[UploadedCaseLaw] = None
    rejectionReason: Optional[str] = None


# Normalized party-role vocabulary the frontend colour-codes into badges.
# Anything outside this set is mapped to "Other" by ``_normalize_party_role``.
PartyRole = Literal[
    "Petitioner",
    "Respondent",
    "Witness",
    "Victim",
    "Accused",
    "Other",
]


class PartyIdentifier(BaseModel):
    """One identity number of a party. ``value`` is ALWAYS masked (last 4 kept)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # aadhaar | pan | passport | voter_id | driving_licence | bank_account |
    # udyam | gstin | cin | other
    type: str = "other"
    label: str = "ID"  # display label, e.g. "Aadhaar", "PAN"
    value: str  # masked, e.g. "XXXX-XXXX-1234", "ABCXX1234X"
    sourceDocId: str = ""  # document it was read from; "" when user-entered


class RelevantPartyItem(BaseModel):
    """
    One party in the Relevant Parties panel.

    Emitted inside document_feature_response payload.parties[] under
    featureType="relevant_parties". Names are taken verbatim from the uploaded
    documents (never invented); ``role`` is a normalized enum the frontend
    colour-codes. Contact and identity fields are PII (SIM-186): auto-generation
    fills them only with values found in the party's own source document, a
    value the user supplies via add/edit_relevant_party always wins, and every
    identity number is masked.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    name: str  # exact name/title as written, e.g. "Rajesh Kumar", "President, BCCI"
    role: PartyRole = "Other"
    details: str  # one neutral sentence on this party's role in the matter
    # Contact fields: as written in the evidence, or user-entered. Left OUT of
    # the payload when unknown (never sent as ""), per the backend contract.
    address: Optional[str] = None  # may span several lines
    contactNumber: Optional[str] = None  # several joined by ", "
    email: Optional[str] = None  # several joined by ", "
    identifiers: List[PartyIdentifier] = []  # masked identity numbers
    officialIdUrl: str = ""  # user-supplied (panel edit); "" on auto-gen
    # Source (SIM-184): the uploaded file the party was first found in, the
    # same id list_of_dates sends; all left out when unknown (user-added).
    sourceDocId: Optional[str] = None
    sourceDocName: Optional[str] = Field(None, max_length=500)
    pageNumber: Optional[int] = Field(None, ge=1)  # page where first named
    isMatched: bool = False  # True when this party carried over from currentState


class RelevantPartiesPayload(BaseModel):
    """Inner `payload` shape for featureType=relevant_parties."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    parties: List[RelevantPartyItem] = []


class AddRelevantPartyRequest(BaseModel):
    """Payload for add_relevant_party (App → Backend → AI). User adds a party."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    workspaceRole: Optional[str] = Field(
        None, validation_alias=AliasChoices("workspaceRole", "workspace_role")
    )
    name: str
    role: Optional[str] = None  # coerced to PartyRole; AI infers when omitted
    details: Optional[str] = None  # contract field; `description` kept for back-compat
    description: Optional[str] = None
    address: Optional[str] = None
    contactNumber: Optional[str] = None
    email: Optional[str] = None
    # [{type, value}]; masked on receipt, so a full number is never stored
    identifiers: Optional[List[Dict[str, Any]]] = None
    officialIdUrl: Optional[str] = None
    timestamp: Optional[str] = None


class EditRelevantPartyRequest(BaseModel):
    """Payload for edit_relevant_party (App → Backend → AI). Edit a party by id."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    partyId: str = Field(
        ..., validation_alias=AliasChoices("partyId", "party_id", "id")
    )
    name: Optional[str] = None
    role: Optional[str] = None
    details: Optional[str] = None  # contract field; `description` kept for back-compat
    description: Optional[str] = None
    address: Optional[str] = None
    contactNumber: Optional[str] = None
    email: Optional[str] = None
    # [{type, value}]; masked on receipt, so a full number is never stored
    identifiers: Optional[List[Dict[str, Any]]] = None
    officialIdUrl: Optional[str] = None
    timestamp: Optional[str] = None


class DeleteRelevantPartyRequest(BaseModel):
    """Payload for delete_relevant_party (App → Backend → AI). Delete by id."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workspaceId: str = Field(
        ..., validation_alias=AliasChoices("workspaceId", "workspace_id")
    )
    userId: str = Field(..., validation_alias=AliasChoices("userId", "user_id"))
    partyId: str = Field(
        ..., validation_alias=AliasChoices("partyId", "party_id", "id")
    )
    timestamp: Optional[str] = None


# ============================================================================
# Strategy & Objective Schemas (AI → Server)
# ============================================================================


class StrategyPayload(BaseModel):
    """
    Schema for a single strategy option.
    """

    strategyId: str
    strategyType: str
    title: str
    description: str
    rationale: str
    preconditions: List[str] = []
    risks: List[str] = []
    downstreamImpact: Dict[str, str] = {}
    relevanceScore: float = 0.0
    compatibleRoles: List[str] = []
    requiresEvidenceTypes: List[str] = []
    estimatedComplexity: str = "MEDIUM"
    status: str = "SUGGESTED"
    createdAt: str  # ISO timestamp

    class Config:
        populate_by_name = True


class StrategiesGeneratedPayload(BaseModel):
    """
    Schema for strategies_generated event (AI_Maverick → Server).
    Emitted after documents are processed and strategies are generated.
    """

    workspaceId: str
    userId: str
    role: str
    isUpdate: bool = False
    strategies: List[StrategyPayload] = []
    strategyCount: int = 0
    basedOnDocuments: int = 0
    averageReadability: float = 0.0
    timestamp: str  # ISO timestamp

    class Config:
        populate_by_name = True


class StrategiesUpdatedPayload(BaseModel):
    """
    Schema for strategies_updated event (AI_Maverick → Server).
    Emitted when new documents are added and strategies are regenerated.
    """

    workspaceId: str
    userId: str
    role: str
    isUpdate: bool = True
    strategies: List[StrategyPayload] = []
    strategyCount: int = 0
    basedOnDocuments: int = 0
    averageReadability: float = 0.0
    timestamp: str  # ISO timestamp

    class Config:
        populate_by_name = True


# ============================================================================
# Legacy Schemas (for backward compatibility)
# ============================================================================


class EvidenceFile(BaseModel):
    """Legacy schema for evidence file data."""

    filename: str
    url: str
    path: str
    uploadedAt: datetime
    id: str = Field(alias="_id")

    class Config:
        populate_by_name = True


class WorkspaceData(BaseModel):
    """Legacy schema for workspace data payload."""

    id: str = Field(alias="_id")
    userId: str
    title: str
    workspaceRole: str
    status: str
    isDeleted: bool = False
    deletedAt: Optional[datetime] = None
    evidenceFiles: List[EvidenceFile] = []
    createdAt: datetime
    updatedAt: datetime
    v: int = Field(default=0, alias="__v")

    class Config:
        populate_by_name = True


class SocketResponse(BaseModel):
    """Legacy schema for socket response data."""

    status: bool
    statusCode: int
    message: str
    data: WorkspaceData
    error: List[Any] = []


class WorkspaceUpdateEvent(BaseModel):
    """Schema for workspace update events."""

    workspace_id: str
    event_type: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    data: dict


class ChatMessage(BaseModel):
    """Schema for chat messages."""

    workspace_id: str
    user_id: str
    message: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    metadata: Optional[dict] = None


class AgentResponse(BaseModel):
    """Schema for agent responses."""

    workspace_id: str
    agent_type: str
    response: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    metadata: Optional[dict] = None
