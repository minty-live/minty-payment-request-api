"""``GET /api/v1/bills/{bill_id}/audit`` - the History panel names the person behind each entry.

``Audit.user_id`` is a UUIDField (a ``uuid.UUID`` once loaded); the name lookup must still find
the user, or the web shows every entry as "System". A row with no user stays unnamed (System)."""

import pytest

from bills.models import Audit
from bills.services.audit_service import log_audit


def _history(api_client, auth_headers, bill):
    resp = api_client.get(f"/api/v1/bills/{bill.id}/audit", **auth_headers)
    assert resp.status_code == 200, resp.content
    return resp.json()


@pytest.mark.django_db
class TestAuditHistoryNames:
    def test_each_entry_carries_the_actors_name_and_email(
        self, api_client, auth_headers, test_user_entity, test_user, draft_bill
    ):
        log_audit(
            draft_bill, Audit.Action.ATTACHMENT_UPLOADED, str(test_user.id), "File 'a.pdf' uploaded"
        )

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_id"] == str(test_user.id)
        assert entry["user_name"] == "Test User"
        assert entry["user_email"] == "test@minty.com"

    def test_an_entry_without_a_user_has_no_name(
        self, api_client, auth_headers, test_user_entity, draft_bill
    ):
        log_audit(draft_bill, Audit.Action.ATTACHMENT_UPLOADED, None, "File 'a.pdf' uploaded")

        [entry] = _history(api_client, auth_headers, draft_bill)

        assert entry["user_id"] == ""
        assert entry["user_name"] == ""


@pytest.mark.django_db
def test_the_payment_list_names_who_recorded_each_payment(
    api_client, auth_headers, test_user_entity, test_user, draft_bill
):
    """``GET /api/v1/bills/{bill_id}/payments`` - ``Payment.created_by`` is a UUIDField too."""
    from datetime import date
    from decimal import Decimal

    from bills.models import Payment

    Payment.objects.create(
        bill=draft_bill,
        payment_date=date(2026, 12, 9),
        amount=Decimal("10.00"),
        payment_status="completed",
        created_by=test_user.id,
    )

    resp = api_client.get(f"/api/v1/bills/{draft_bill.id}/payments", **auth_headers)
    assert resp.status_code == 200, resp.content
    [payment] = resp.json()["payments"]
    assert payment["created_by"] == str(test_user.id)
    assert payment["created_by_name"] == "Test User"
