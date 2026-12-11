"""A submitted payment request always has its invoice file (the user, 2026-12-11).

MBIREB-222813101226 (2026-12-10) was created by ``POST /bills/submit/`` and its file was sent
after; the upload died with its worker and the request stayed "Payment Requested" with nothing
attached. Since then the web saves a draft, uploads the files, and only then moves it to
submitted - and the server refuses every move to submitted without a file, and the removal of a
non-draft request's last file. ``POST /bills/submit/`` (which can never carry a file) is gone.
"""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from bills.models import Attachment, Bill
from bills.services.attachment_service import serialize_attachment
from bills.tests.conftest import attach_invoice

NEEDS_FILE = "Add the invoice attachment before you submit this payment request."
LAST_FILE = "I need at least one attachment on a payment, so this one has to stay."

SUBMIT = {
    "status": "submitted",
    "invoice_date": "2026-01-15",
    "due_date": "2026-02-15",
    "line_items": [
        {"description": "Line", "quantity": "1", "unit_amount": "100.00", "line_amount": "100.00"}
    ],
}


def _put(api_client, auth_headers, bill, body):
    return api_client.put(
        f"/api/v1/bills/{bill.id}", data=json.dumps(body), content_type="application/json", **auth_headers
    )


def _return(api_client, auth_headers, bill, action):
    return api_client.post(
        f"/api/v1/bills/{bill.id}/return/",
        data=json.dumps({"status": action}),
        content_type="application/json",
        **auth_headers,
    )


def _signed_client():
    return MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/signed"})


@pytest.mark.django_db
class TestSubmitNeedsAFile:
    def test_a_draft_without_a_file_is_not_submitted(self, api_client, auth_headers, draft_bill, test_user_entity):
        resp = _put(api_client, auth_headers, draft_bill, SUBMIT)
        assert resp.status_code == 422
        assert NEEDS_FILE in resp.json()["detail"]
        draft_bill.refresh_from_db()
        assert draft_bill.status == Bill.Status.DRAFT

    @patch("bills.services.attachment_service._get_s3_client")
    def test_a_draft_with_a_file_is_submitted(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user_entity
    ):
        mock_s3.return_value = _signed_client()
        resp = _put(api_client, auth_headers, draft_bill_with_attachment, SUBMIT)
        assert resp.status_code == 200
        assert resp.json()["status"] == "submitted"

    def test_a_deleted_file_does_not_count(self, api_client, auth_headers, draft_bill, test_user_entity):
        Attachment.objects.filter(pk=attach_invoice(draft_bill).attachment_id).update(is_deleted=True)
        resp = _put(api_client, auth_headers, draft_bill, SUBMIT)
        assert resp.status_code == 422
        assert NEEDS_FILE in resp.json()["detail"]

    def test_a_returned_request_without_a_file_is_not_resubmitted(
        self, api_client, auth_headers, draft_bill, test_user_entity
    ):
        Bill.objects.filter(pk=draft_bill.pk).update(status=Bill.Status.RETURNED)
        resp = _return(api_client, auth_headers, draft_bill, "returned")
        assert resp.status_code == 422
        assert resp.json()["detail"] == NEEDS_FILE
        draft_bill.refresh_from_db()
        assert draft_bill.status == Bill.Status.RETURNED

    @patch("bills.services.attachment_service._get_s3_client")
    def test_a_returned_request_with_a_file_is_resubmitted(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user_entity
    ):
        mock_s3.return_value = _signed_client()
        Bill.objects.filter(pk=draft_bill_with_attachment.pk).update(status=Bill.Status.RETURNED)
        resp = _return(api_client, auth_headers, draft_bill_with_attachment, "returned")
        assert resp.status_code == 200
        assert resp.json()["status"] == "submitted"

    @patch("bills.services.attachment_service._get_s3_client")
    def test_a_submitted_request_without_a_file_can_still_be_edited(
        self, mock_s3, api_client, auth_headers, draft_bill, test_user_entity
    ):
        # older data (like MBIREB-222813101226): the rule is on the MOVE to submitted, so the
        # request can still be edited and given its file
        mock_s3.return_value = _signed_client()
        Bill.objects.filter(pk=draft_bill.pk).update(status=Bill.Status.SUBMITTED)
        resp = _put(api_client, auth_headers, draft_bill, {"description": "Fixed", "status": "submitted"})
        assert resp.status_code == 200
        assert resp.json()["description"] == "Fixed"

    def test_submit_endpoint_is_gone(self, api_client, auth_headers, test_user_entity):
        resp = api_client.post(
            "/api/v1/bills/submit/", data=json.dumps({}), content_type="application/json", **auth_headers
        )
        assert resp.status_code in (404, 405)
        assert not Bill.objects.exists()


@pytest.mark.django_db
class TestLastFileStays:
    @patch("bills.services.attachment_service._get_s3_client")
    def test_the_last_file_of_a_submitted_request_stays(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user_entity
    ):
        mock_s3.return_value = _signed_client()
        bill = draft_bill_with_attachment
        Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.SUBMITTED)
        ba_id = bill.bill_attachments.first().id
        resp = api_client.delete(f"/api/v1/bills/{bill.id}/attachments/{ba_id}", **auth_headers)
        assert resp.status_code == 422
        assert resp.json()["detail"] == LAST_FILE
        assert bill.bill_attachments.count() == 1

    @patch("bills.services.attachment_service._get_s3_client")
    def test_one_of_two_files_may_go(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user_entity
    ):
        mock_s3.return_value = _signed_client()
        bill = draft_bill_with_attachment
        attach_invoice(bill, name="second.pdf")
        Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.SUBMITTED)
        ba_id = bill.bill_attachments.first().id
        resp = api_client.delete(f"/api/v1/bills/{bill.id}/attachments/{ba_id}", **auth_headers)
        assert resp.status_code == 200
        assert bill.bill_attachments.count() == 1

    @patch("bills.services.attachment_service._get_s3_client")
    def test_a_draft_may_lose_its_last_file(
        self, mock_s3, api_client, auth_headers, draft_bill_with_attachment, test_user_entity
    ):
        mock_s3.return_value = _signed_client()
        bill = draft_bill_with_attachment
        ba_id = bill.bill_attachments.first().id
        resp = api_client.delete(f"/api/v1/bills/{bill.id}/attachments/{ba_id}", **auth_headers)
        assert resp.status_code == 200
        assert bill.bill_attachments.count() == 0


@pytest.mark.django_db
class TestUploadAndLinkLogs:
    @patch("bills.services.attachment_service._get_s3_client")
    def test_an_upload_logs_its_start_and_how_long_each_step_took(
        self, mock_s3, api_client, auth_headers, draft_bill, test_user_entity, caplog
    ):
        mock_s3.return_value = _signed_client()
        file = SimpleUploadedFile("invoice.pdf", b"%PDF-1.4 fake", content_type="application/pdf")
        with caplog.at_level(logging.INFO, logger="minty-api"):
            resp = api_client.post(f"/api/v1/bills/{draft_bill.id}/attachments", data={"files": file}, **auth_headers)
        assert resp.status_code == 201
        lines = [r.getMessage() for r in caplog.records if r.name == "minty-api"]
        started = [m for m in lines if m.startswith("Upload started")]
        stored = [m for m in lines if m.startswith("Upload stored")]
        assert started == ["Upload started name=invoice.pdf type=application/pdf bytes=13"]
        assert len(stored) == 1
        assert "type=application/pdf bytes_in=13 bytes_stored=13 prepare_ms=" in stored[0]
        assert "store_ms=" in stored[0]
        assert lines.index(started[0]) < lines.index(stored[0])

    @patch("bills.services.attachment_service._get_s3_client")
    def test_a_link_that_cannot_be_made_is_logged_and_left_empty(
        self, mock_s3, draft_bill_with_attachment, caplog
    ):
        mock_s3.side_effect = RuntimeError("no client")
        attachment = draft_bill_with_attachment.bill_attachments.first().attachment
        with caplog.at_level(logging.ERROR, logger="minty-api"):
            out = serialize_attachment(attachment)
        assert out["download_url"] == ""
        failed = [r for r in caplog.records if r.getMessage().startswith("Download link failed")]
        assert len(failed) == 1
        assert f"attachment={attachment.id}" in failed[0].getMessage()
        assert failed[0].exc_info is not None
