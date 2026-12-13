"""Webhook delivery log, test sends and the built-in mock receiver."""

import hmac
import json

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.security import WRITE_AUTH
from app.errors import ApiError
from app.models import MockWebhookReceipt, WebhookDelivery
from app.schemas import DeliveryPage, MockReceiptOut, MockReceiptPage, TestWebhookRequest, WebhookDeliveryOut
from app.services.notifier import SIGNATURE_HEADER, resolve_target, send, sign
from app.timeutil import utcnow

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


@router.get("/deliveries", response_model=DeliveryPage, summary="Webhook delivery log (newest first)")
def list_deliveries(
    incident_id: int | None = Query(None),
    success: bool | None = Query(None),
    event: str | None = Query(None, description="incident.created, incident.escalated or test"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> DeliveryPage:
    conds = []
    if incident_id is not None:
        conds.append(WebhookDelivery.incident_id == incident_id)
    if success is not None:
        conds.append(WebhookDelivery.success == success)
    if event:
        conds.append(WebhookDelivery.event == event)
    total = db.scalar(select(func.count()).select_from(WebhookDelivery).where(*conds)) or 0
    rows = db.scalars(
        select(WebhookDelivery).where(*conds).order_by(WebhookDelivery.id.desc()).limit(limit).offset(offset)
    ).all()
    return DeliveryPage(total=total, limit=limit, offset=offset, items=[WebhookDeliveryOut.model_validate(r) for r in rows])


@router.get("/deliveries/{delivery_id}", response_model=WebhookDeliveryOut, summary="One delivery")
def get_delivery(delivery_id: int, db: Session = Depends(get_db)) -> WebhookDeliveryOut:
    row = db.get(WebhookDelivery, delivery_id)
    if row is None:
        raise ApiError(404, "delivery_not_found", f"No webhook delivery with id {delivery_id}")
    return WebhookDeliveryOut.model_validate(row)


@router.post("/test", dependencies=[WRITE_AUTH], response_model=WebhookDeliveryOut, summary="Send a test alert now and show the result")
def send_test(request: Request, body: TestWebhookRequest | None = None, db: Session = Depends(get_db)) -> WebhookDeliveryOut:
    """Sends synchronously (with the normal retries), so the response shows whether it arrived."""
    base_url = str(request.base_url)
    target = str(body.url) if body and body.url else resolve_target(base_url)
    delivery = WebhookDelivery(
        incident_id=None,
        event="test",
        target_url=target,
        payload={
            "event": "test",
            "text": "Event Watchdog test alert: if you can read this, webhooks are working.",
            "sent_at": utcnow().isoformat() + "Z",
        },
    )
    db.add(delivery)
    db.commit()
    return WebhookDeliveryOut.model_validate(send(db, delivery))


# ------------------------------------------------------------------ mock receiver


@router.post("/mock-receiver", dependencies=[WRITE_AUTH], summary="Simulated external webhook endpoint (stands in for Slack or PagerDuty)")
async def mock_receive(
    request: Request,
    status: int = Query(200, ge=200, le=599, description="Status code to answer with: use 500 or 503 to test retries"),
    db: Session = Depends(get_db),
):
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        raise ApiError(400, "invalid_payload", "Webhook body must be a JSON object") from None

    secret = get_settings().webhook_secret
    signature = request.headers.get(SIGNATURE_HEADER)
    valid = hmac.compare_digest(signature, sign(raw, secret)) if secret and signature else (False if secret else None)

    receipt = MockWebhookReceipt(
        event=request.headers.get("X-Watchdog-Event") or payload.get("event"),
        delivery_id=request.headers.get("X-Watchdog-Delivery"),
        signature=signature,
        signature_valid=valid,
        responded_status=status,
        payload=payload,
    )
    db.add(receipt)
    db.commit()
    return JSONResponse(status_code=status, content={"received": True, "receipt_id": receipt.id, "status": status})


@router.get("/mock-receiver", response_model=MockReceiptPage, summary="What the mock receiver has been sent")
def mock_list(limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)) -> MockReceiptPage:
    total = db.scalar(select(func.count()).select_from(MockWebhookReceipt)) or 0
    rows = db.scalars(select(MockWebhookReceipt).order_by(MockWebhookReceipt.id.desc()).limit(limit)).all()
    return MockReceiptPage(total=total, items=[MockReceiptOut.model_validate(r) for r in rows])


@router.delete("/mock-receiver", dependencies=[WRITE_AUTH], summary="Clear the mock receiver's inbox")
def mock_clear(db: Session = Depends(get_db)) -> dict:
    n = db.execute(delete(MockWebhookReceipt)).rowcount
    db.commit()
    return {"deleted": n}
