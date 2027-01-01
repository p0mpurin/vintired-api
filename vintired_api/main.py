"""FastAPI entry point for the OpenAPI contract in ../openapi.yaml."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import NotFound, Unsupported, VintiredProblem
from .guard import GuardMiddleware
from .service import VintiredService
from .store import new_id


log = logging.getLogger("vintired")
service = VintiredService()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    service.start()
    try:
        yield
    finally:
        service.shutdown()


app = FastAPI(title="Vintired seller API", version="1.0.0", lifespan=lifespan)
app.add_middleware(GuardMiddleware, store=service.store, token=service.settings.api_token)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(service.settings.allow_origins),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
router = APIRouter(prefix="/v1")


# ---------------------------------------------------------------------------
# Request schemas


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Money(ContractModel):
    amountMinor: int = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class LocalDetails(ContractModel):
    sku: str | None = Field(default=None, min_length=1)
    storageLocation: str | None = Field(default=None, min_length=1)
    purchaseCost: Money | None = None
    notes: str | None = Field(default=None, min_length=1)


class DraftInput(ContractModel):
    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    price: Money | None = None
    categoryId: str | None = Field(default=None, min_length=1)
    attributes: dict[str, Any] | None = None
    photoIds: list[str] | None = None
    local: LocalDetails | None = None

    @model_validator(mode="after")
    def at_least_one(self) -> "DraftInput":
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        return self

    @field_validator("photoIds")
    @classmethod
    def unique_photos(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("photoIds must be unique")
        return value


class ReplaceDraft(ContractModel):
    expectedRevision: int = Field(ge=1)
    draft: DraftInput


class Revision(ContractModel):
    expectedRevision: int = Field(ge=1)


class Publish(ContractModel):
    expectedRevision: int = Field(ge=1)
    publishAt: datetime | None = None


class ListingChanges(ContractModel):
    title: str | None = Field(default=None, min_length=1)
    description: str | None = None
    price: Money | None = None
    categoryId: str | None = Field(default=None, min_length=1)
    attributes: dict[str, Any] | None = None
    photoIds: list[str] | None = None

    @model_validator(mode="after")
    def at_least_one(self) -> "ListingChanges":
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        return self

    @field_validator("photoIds")
    @classmethod
    def unique_photos(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("photoIds must be unique")
        return value


class EditListing(ContractModel):
    expectedRevision: int = Field(ge=1)
    changes: ListingChanges


class LocalUpdate(ContractModel):
    expectedRevision: int = Field(ge=1)
    local: LocalDetails


class Visibility(ContractModel):
    expectedRevision: int = Field(ge=1)
    visible: bool


class Reply(ContractModel):
    text: str = Field(min_length=1)
    photoIds: list[str] | None = None
    replyTo: str | None = None

    @field_validator("photoIds")
    @classmethod
    def unique_photos(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("photoIds must be unique")
        return value


class NewOffer(ContractModel):
    listingIds: list[str] = Field(min_length=1)
    price: Money

    @field_validator("listingIds")
    @classmethod
    def unique_listings(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("listingIds must be unique")
        return value


class Decision(ContractModel):
    expectedRevision: int = Field(ge=1)
    action: Literal["accept", "decline", "counter"]
    price: Money | None = None

    @model_validator(mode="after")
    def price_rule(self) -> "Decision":
        if self.action == "counter" and self.price is None:
            raise ValueError("price is required for a counteroffer")
        if self.action in ("accept", "decline") and self.price is not None:
            raise ValueError("price is only allowed for a counteroffer")
        return self


class Packing(ContractModel):
    expectedRevision: int = Field(ge=1)
    packing: Literal["unpacked", "packed", "handed_over"]


class LabelRequest(ContractModel):
    expectedRevision: int = Field(ge=1)
    format: Literal["pdf", "qr"]


class SyncRequest(ContractModel):
    mode: Literal["full", "incremental"]
    resources: list[str] | None = None


# ---------------------------------------------------------------------------
# Helpers


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or new_id("req"))


def _problem(request: Request, exc: VintiredProblem) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_dict(_request_id(request)))


@app.exception_handler(VintiredProblem)
async def handle_problem(request: Request, exc: VintiredProblem) -> JSONResponse:
    return _problem(request, exc)


@app.exception_handler(RequestValidationError)
async def handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
    issues: list[dict[str, Any]] = []
    for error in exc.errors():
        location = error.get("loc") or ()
        parts = [str(p) for p in location if p not in ("body", "query", "path")]
        issues.append({
            "field": "/" + "/".join(parts) if parts else "/",
            "message": str(error.get("msg") or "Invalid value"),
            "code": str(error.get("type") or "invalid"),
        })
    problem = VintiredProblem(
        code="validation_error",
        message="One or more request fields are invalid.",
        status_code=422,
        issues=issues,
    )
    return _problem(request, problem)


@app.exception_handler(HTTPException)
async def handle_http(request: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
    problem = VintiredProblem(code="http_error", message=detail, status_code=exc.status_code)
    return _problem(request, problem)


@app.exception_handler(Exception)
async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.exception("Unhandled error")
    problem = VintiredProblem(
        code="internal_error",
        message=f"{type(exc).__name__}: {exc}",
        status_code=500,
    )
    return _problem(request, problem)


def _body(value: BaseModel, *, exclude_none: bool = False) -> dict[str, Any]:
    return value.model_dump(mode="json", exclude_none=exclude_none)


# ---------------------------------------------------------------------------
# Account / sync / jobs


@router.get("/account")
def get_account() -> dict[str, Any]:
    return service.account()


@router.post("/account/connection")
def start_connection() -> dict[str, Any]:
    raise Unsupported(
        "No authorized connection route is configured for Vinted. Use the local session import before starting the service.",
        code="connection_unavailable",
    )


@router.delete("/account/connection", status_code=204)
def disconnect_account() -> Response:
    service.disconnect()
    return Response(status_code=204)


@router.post("/sync", status_code=202)
def start_sync(body: SyncRequest) -> dict[str, Any]:
    return service.start_sync(_body(body, exclude_none=True))


@router.get("/jobs/{jobId}", status_code=202)
def get_job(jobId: str) -> dict[str, Any]:
    job = service.get_job(jobId)
    if not job:
        raise NotFound("Job")
    return job


@router.get("/jobs")
def list_jobs(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    state: Literal["queued", "scheduled", "running", "succeeded", "failed", "cancelled", "needs_review"] | None = None,
) -> dict[str, Any]:
    return service.list_jobs(cursor=cursor, limit=limit, state=state)


@router.post("/jobs/{jobId}/cancel")
def cancel_job(jobId: str) -> dict[str, Any]:
    return service.cancel_job(jobId)


@router.get("/sync/checkpoint")
def get_checkpoint() -> dict[str, Any]:
    return service.checkpoint()


@router.get("/sync/changes")
def list_changes(
    after: str = Query(min_length=1),
    limit: int = Query(default=100, ge=1, le=250),
    waitSeconds: int = Query(default=0, ge=0, le=30),
) -> dict[str, Any]:
    return service.changes(after=after, limit=limit)


# ---------------------------------------------------------------------------
# Media


@router.post("/media", status_code=201)
async def upload_photo(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    return service.save_media(data, file.content_type, file.filename)


@router.get("/media/{mediaId}")
def get_photo(mediaId: str) -> Response:
    data, content_type, _row = service.read_media_bytes(mediaId)
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "private, max-age=3600"})


# ---------------------------------------------------------------------------
# Catalog


@router.get("/catalog/categories")
def list_categories(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    parentId: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    return service.list_categories(cursor=cursor, limit=limit, parent=parentId, q=q)


@router.get("/catalog/categories/{categoryId}/requirements")
def get_requirements(categoryId: str) -> dict[str, Any]:
    return service.requirements(service_parse_category(categoryId))


@router.get("/catalog/categories/{categoryId}/fields/{fieldKey}/choices")
def list_choices(
    categoryId: str,
    fieldKey: str,
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    q: str | None = None,
) -> dict[str, Any]:
    return service.list_choices(service_parse_category(categoryId), fieldKey, cursor=cursor, limit=limit, q=q)


def service_parse_category(category_id: str) -> int:
    from .service import parse_int_id

    return parse_int_id(category_id, "cat")


# ---------------------------------------------------------------------------
# Drafts


@router.get("/drafts")
def list_drafts(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    state: Literal["draft", "scheduled", "publishing", "published", "needs_review"] | None = None,
) -> dict[str, Any]:
    return service.list_drafts(cursor=cursor, limit=limit, state=state)


@router.post("/drafts", status_code=201)
def create_draft(body: DraftInput) -> dict[str, Any]:
    return service.create_draft(_body(body, exclude_none=True))


@router.get("/drafts/{draftId}")
def get_draft(draftId: str) -> dict[str, Any]:
    return service.get_draft(draftId)


@router.delete("/drafts/{draftId}", status_code=204)
def delete_draft(draftId: str, expectedRevision: int = Query(ge=1)) -> Response:
    service.delete_draft(draftId, expectedRevision)
    return Response(status_code=204)


@router.post("/drafts/{draftId}/replace")
def replace_draft(draftId: str, body: ReplaceDraft) -> dict[str, Any]:
    return service.replace_draft(draftId, body.expectedRevision, _body(body.draft, exclude_none=True))


@router.post("/drafts/{draftId}/validate")
def validate_draft(draftId: str, body: Revision) -> dict[str, Any]:
    return service.validate_draft(draftId, body.expectedRevision)


@router.post("/drafts/{draftId}/publish", status_code=202)
def publish_draft(draftId: str, body: Publish) -> dict[str, Any]:
    publish_at = body.publishAt.isoformat() if body.publishAt else None
    return service.publish_draft(draftId, body.expectedRevision, publish_at)


# ---------------------------------------------------------------------------
# Listings


@router.get("/listings")
def list_listings(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    state: Literal["active", "pending", "reserved", "hidden", "sold", "removed", "expired", "unknown"] | None = None,
    q: str | None = None,
    updatedSince: str | None = None,
    sku: str | None = None,
) -> dict[str, Any]:
    return service.list_listings(
        cursor=cursor, limit=limit, state=state, q=q, updated_since=updatedSince, sku=sku,
    )


@router.get("/listings/{listingId}")
def get_listing(listingId: str) -> dict[str, Any]:
    return service.get_listing(listingId)


@router.delete("/listings/{listingId}", status_code=202)
def remove_listing(listingId: str, expectedRevision: int = Query(ge=1)) -> dict[str, Any]:
    return service.remove_listing(listingId, expectedRevision)


@router.post("/listings/{listingId}/edit", status_code=202)
def edit_listing(listingId: str, body: EditListing) -> dict[str, Any]:
    changes = _body(body.changes, exclude_none=True)
    return service.update_listing(listingId, {"expectedRevision": body.expectedRevision, "changes": changes})


@router.post("/listings/{listingId}/local")
def set_local_details(listingId: str, body: LocalUpdate) -> dict[str, Any]:
    return service.set_local_details(listingId, body.expectedRevision, _body(body.local, exclude_none=True))


@router.post("/listings/{listingId}/visibility", status_code=202)
def set_visibility(listingId: str, body: Visibility) -> dict[str, Any]:
    return service.set_visibility(listingId, body.expectedRevision, body.visible)


# ---------------------------------------------------------------------------
# Inbox / offers


@router.get("/conversations")
def list_conversations(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    unreadOnly: bool | None = None,
    listingId: str | None = None,
) -> dict[str, Any]:
    return service.list_conversations(
        cursor=cursor, limit=limit, unread_only=unreadOnly, listing_id=listingId,
    )


@router.get("/conversations/{conversationId}")
def get_conversation(conversationId: str) -> dict[str, Any]:
    return service.get_conversation(conversationId)


@router.get("/conversations/{conversationId}/messages")
def list_messages(
    conversationId: str,
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
) -> dict[str, Any]:
    return service.list_messages(conversationId, cursor=cursor, limit=limit)


@router.post("/conversations/{conversationId}/messages", status_code=202)
def send_message(conversationId: str, body: Reply) -> dict[str, Any]:
    return service.send_message(conversationId, _body(body, exclude_none=True))


@router.get("/conversations/{conversationId}/messages/{messageId}")
def get_message(conversationId: str, messageId: str) -> dict[str, Any]:
    return service.get_message(conversationId, messageId)


@router.get("/offers")
def list_offers(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    conversationId: str | None = None,
    state: Literal["pending", "accepted", "declined", "countered", "expired", "withdrawn"] | None = None,
) -> dict[str, Any]:
    return service.list_offers(
        cursor=cursor, limit=limit, conversation_id=conversationId, state=state,
    )


@router.get("/offers/{offerId}")
def get_offer(offerId: str) -> dict[str, Any]:
    return service.get_offer(offerId)


@router.post("/conversations/{conversationId}/offers", status_code=202)
def create_offer(conversationId: str, body: NewOffer) -> dict[str, Any]:
    return service.create_offer(conversationId, body.listingIds, _body(body.price))


@router.post("/offers/{offerId}/respond", status_code=202)
def respond_offer(offerId: str, body: Decision) -> dict[str, Any]:
    return service.respond_to_offer(offerId, _body(body, exclude_none=True))


# ---------------------------------------------------------------------------
# Orders / labels


@router.get("/orders")
def list_orders(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    state: Literal["awaiting_payment", "paid", "shipped", "delivered", "completed", "cancelled", "disputed", "returned", "refunded", "unknown"] | None = None,
    updatedSince: str | None = None,
    shipBefore: str | None = None,
) -> dict[str, Any]:
    return service.list_orders(
        cursor=cursor, limit=limit, state=state, updated_since=updatedSince, ship_before=shipBefore,
    )


@router.get("/orders/{orderId}")
def get_order(orderId: str) -> dict[str, Any]:
    return service.get_order(orderId)


@router.post("/orders/{orderId}/packing")
def set_packing(orderId: str, body: Packing) -> dict[str, Any]:
    return service.set_packing(orderId, body.expectedRevision, body.packing)


@router.post("/orders/{orderId}/labels", status_code=202)
def request_label(orderId: str, body: LabelRequest) -> dict[str, Any]:
    return service.request_label(orderId, body.expectedRevision, body.format)


@router.get("/labels/{labelId}")
def get_label(labelId: str) -> dict[str, Any]:
    return service.get_label(labelId)


@router.get("/labels/{labelId}/file")
def download_label(labelId: str) -> Response:
    data, content_type, state = service.read_label_file(labelId)
    if state != "ready":
        raise VintiredProblem(code="label_not_ready", message="The label is not ready.", status_code=409)
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "no-store"})


@router.post("/labels/{labelId}/printed")
def mark_label_printed(labelId: str, body: Revision) -> dict[str, Any]:
    return service.mark_label_printed(labelId, body.expectedRevision)


@router.get("/orders/{orderId}/tracking")
def get_tracking(orderId: str) -> dict[str, Any]:
    return service.tracking(orderId)


@router.get("/orders/{orderId}/disputes")
def list_disputes(
    orderId: str,
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
) -> dict[str, Any]:
    return service.list_disputes(orderId, cursor=cursor, limit=limit)


# ---------------------------------------------------------------------------
# Notifications / research / reports


@router.get("/notifications")
def list_notifications(
    cursor: str | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    unreadOnly: bool | None = None,
) -> dict[str, Any]:
    return service.list_notifications(cursor=cursor, limit=limit, unread_only=unreadOnly)


@router.get("/notifications/{notificationId}")
def get_notification(notificationId: str) -> dict[str, Any]:
    return service.get_notification(notificationId)


@router.post("/notifications/{notificationId}/read")
def mark_notification_read(notificationId: str) -> dict[str, Any]:
    return service.mark_notification_read(notificationId)


@router.get("/research/comparables")
def get_comparables(
    q: str = Query(min_length=1),
    categoryId: str | None = None,
    condition: str | None = None,
    currency: str = "EUR",
) -> dict[str, Any]:
    return service.research(q=q, category_id=categoryId, condition=condition, currency=currency)


@router.get("/reports/sales")
def get_sales_report(
    from_: str = Query(alias="from"),
    to_: str = Query(alias="to"),
    currency: str = Query(min_length=1),
) -> dict[str, Any]:
    return service.report(from_date=from_, to_date=to_, currency=currency)


app.include_router(router)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "vintired-api", "version": "1.0.0"}


@app.get("/openapi.yaml")
def contract() -> Response:
    path = Path(__file__).resolve().parent.parent / "openapi.yaml"
    if not path.exists():
        raise NotFound("OpenAPI contract")
    return Response(content=path.read_bytes(), media_type="application/yaml")
