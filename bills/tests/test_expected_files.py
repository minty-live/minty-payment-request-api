"""Files a save expected, and a bill missing them (the user, 2026-12-11).

Before uploading, the web records the files a save will send (``POST …/attachments/expected``);
each upload that fails is logged with the bill, the file and B2's error and noted in the bill's
history. A bill whose expected files didn't all arrive - an upload failed, or none came within
two minutes (the browser closed) - is listed by ``POST /bills/attachments-missing/`` for the
pop-up; if it was submitted or returned and isn't on Xero it goes back to Draft. Uploading the
missing files again resolves it. Kept in ``bill_audit``, no schema change.
"""

import json
import logging
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from minty_shared.storage import StorageError

from bills.models import Audit, Bill
from bills.services import expected_files
from bills.services.audit_service import log_audit
from bills.tests.conftest import attach_invoice

SUBMIT = {"status": "submitted", "invoice_date": "2026-01-15", "due_date": "2026-02-15"}


def _expect(api_client, auth_headers, bill, *names):
    return api_client.post(
        f"/api/v1/bills/{bill.id}/attachments/expected",
        data=json.dumps({"names": list(names)}),
        content_type="application/json",
        **auth_headers,
    )


def _upload(api_client, auth_headers, bill, name="invoice.pdf"):
    file = SimpleUploadedFile(name, b"%PDF-1.4 fake", content_type="application/pdf")
    return api_client.post(f"/api/v1/bills/{bill.id}/attachments", data={"files": file}, **auth_headers)


def _missing(api_client, auth_headers):
    return api_client.post("/api/v1/bills/attachments-missing/", **auth_headers)


def _b2_down():
    """put_file giving up, chained to B2's own error the way minty_shared raises it."""

    def fail(*_a, **_k):
        try:
            raise ConnectionError("Read timeout on endpoint URL")
        except ConnectionError as b2:
            raise StorageError("Upload of k failed") from b2

    return patch("bills.services.attachment_service.put_file", side_effect=fail)


def _s3():
    return patch(
        "bills.services.attachment_service._get_s3_client",
        return_value=MagicMock(**{"generate_presigned_url.return_value": "https://s3.test/signed"}),
    )


def _age(bill, minutes):
    Audit.objects.filter(bill=bill, action=Audit.Action.ATTACHMENT_EXPECTED).update(
        created_at=timezone.now() - timedelta(minutes=minutes)
    )


@pytest.fixture
def submitted_bill(draft_bill):
    attach_invoice(draft_bill)
    Bill.objects.filter(pk=draft_bill.pk).update(status=Bill.Status.SUBMITTED, reference="PR-0042")
    draft_bill.refresh_from_db()
    return draft_bill


@pytest.mark.django_db
class TestExpectedFiles:
    def test_each_expected_file_is_in_the_history(self, api_client, auth_headers, draft_bill, test_user_entity):
        resp = _expect(api_client, auth_headers, draft_bill, "a.pdf", "b.pdf")
        assert resp.status_code == 204
        details = list(
            Audit.objects.filter(bill=draft_bill, action=Audit.Action.ATTACHMENT_EXPECTED)
            .order_by("created_at")
            .values_list("detail", flat=True)
        )
        assert details == ["File 'a.pdf' expected", "File 'b.pdf' expected"]

    def test_sending_a_missing_file_again_expects_nothing_new(
        self, api_client, auth_headers, draft_bill, test_user_entity
    ):
        _expect(api_client, auth_headers, draft_bill, "a.pdf", "b.pdf")
        _expect(api_client, auth_headers, draft_bill, "a-again.pdf", "c.pdf", "d.pdf")
        assert expected_files.outstanding(draft_bill) == 3

    def test_no_names_is_refused(self, api_client, auth_headers, draft_bill, test_user_entity):
        assert _expect(api_client, auth_headers, draft_bill).status_code == 422

    def test_an_upload_that_lands_settles_its_expectation(
        self, api_client, auth_headers, draft_bill, test_user_entity
    ):
        _expect(api_client, auth_headers, draft_bill, "invoice.pdf")
        with _s3():
            assert _upload(api_client, auth_headers, draft_bill).status_code == 201
        assert expected_files.outstanding(draft_bill) == 0
        _age(draft_bill, 5)
        assert not expected_files.is_missing(draft_bill)

    def test_a_bank_slip_entry_is_not_an_invoice_upload(self, draft_bill, test_user, test_user_entity):
        expected_files.expect_files(draft_bill, ["invoice.pdf"], str(test_user.id))
        log_audit(draft_bill, Audit.Action.ATTACHMENT_UPLOADED, str(test_user.id), "Bank slip uploaded to Xero invoice #1")
        assert expected_files.outstanding(draft_bill) == 1


@pytest.mark.django_db
class TestAFailedUpload:
    def test_is_logged_with_the_bill_the_file_and_b2s_error(
        self, api_client, auth_headers, draft_bill, test_user_entity, caplog
    ):
        _expect(api_client, auth_headers, draft_bill, "invoice.pdf")
        with _s3(), _b2_down(), caplog.at_level(logging.INFO, logger="minty-api"):
            resp = _upload(api_client, auth_headers, draft_bill)
        assert resp.status_code == 422
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert (
            f"Upload failed bill={draft_bill.id} name=invoice.pdf "
            "error=ConnectionError: Read timeout on endpoint URL"
        ) in errors
        assert Audit.objects.filter(
            bill=draft_bill, action=Audit.Action.ATTACHMENT_UPLOAD_FAILED, detail="File 'invoice.pdf' didn't upload"
        ).exists()
        assert expected_files.is_missing(draft_bill)

    def test_sends_an_unpublished_submitted_request_back_to_draft(
        self, api_client, auth_headers, submitted_bill, test_user_entity
    ):
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, submitted_bill, "page2.pdf")
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.DRAFT
        assert Audit.objects.filter(
            bill=submitted_bill,
            action=Audit.Action.STATUS_CHANGED,
            detail="Back to draft: some attachments didn't upload (was submitted)",
        ).exists()

    def test_sends_a_returned_request_back_to_draft(self, api_client, auth_headers, submitted_bill, test_user_entity):
        Bill.objects.filter(pk=submitted_bill.pk).update(status=Bill.Status.RETURNED)
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, submitted_bill, "page2.pdf")
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.DRAFT

    def test_leaves_a_published_request_as_it_is(self, api_client, auth_headers, submitted_bill, test_user_entity):
        Bill.objects.filter(pk=submitted_bill.pk).update(published=Bill.PublishStatus.PUBLISHED)
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, submitted_bill, "page2.pdf")
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.SUBMITTED
        assert expected_files.is_missing(submitted_bill)

    def test_leaves_a_paid_request_as_it_is(self, api_client, auth_headers, submitted_bill, test_user_entity):
        Bill.objects.filter(pk=submitted_bill.pk).update(status=Bill.Status.PAID)
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, submitted_bill, "page2.pdf")
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.PAID

    def test_holds_the_submit_until_the_file_is_uploaded_again(
        self, api_client, auth_headers, draft_bill, test_user_entity
    ):
        attach_invoice(draft_bill)
        _expect(api_client, auth_headers, draft_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, draft_bill, "page2.pdf")
        put = lambda: api_client.put(  # noqa: E731
            f"/api/v1/bills/{draft_bill.id}", data=json.dumps(SUBMIT), content_type="application/json", **auth_headers
        )
        refused = put()
        assert refused.status_code == 422
        assert expected_files.MISSING in refused.json()["detail"]

        # again, under another name: it counts
        _expect(api_client, auth_headers, draft_bill, "page2-retake.pdf")
        with _s3():
            assert _upload(api_client, auth_headers, draft_bill, "page2-retake.pdf").status_code == 201
        assert not expected_files.is_missing(draft_bill)
        with _s3():
            assert put().status_code == 200

    def test_a_returned_request_is_not_resubmitted_while_files_are_out(
        self, api_client, auth_headers, submitted_bill, test_user_entity, test_user
    ):
        Bill.objects.filter(pk=submitted_bill.pk).update(status=Bill.Status.RETURNED)
        expected_files.expect_files(submitted_bill, ["page2.pdf"], str(test_user.id))
        resp = api_client.post(
            f"/api/v1/bills/{submitted_bill.id}/return/",
            data=json.dumps({"status": "returned"}),
            content_type="application/json",
            **auth_headers,
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == expected_files.MISSING


@pytest.mark.django_db
class TestTheMissingList:
    def test_lists_a_failed_upload_at_once(self, api_client, auth_headers, submitted_bill, test_user_entity):
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        with _s3(), _b2_down():
            _upload(api_client, auth_headers, submitted_bill, "page2.pdf")
        resp = _missing(api_client, auth_headers)
        assert resp.status_code == 200
        assert resp.json() == [{"id": str(submitted_bill.id), "reference": "PR-0042"}]

    def test_a_file_never_sent_counts_after_two_minutes_only(
        self, api_client, auth_headers, submitted_bill, test_user_entity
    ):
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        assert _missing(api_client, auth_headers).json() == []
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.SUBMITTED

        _age(submitted_bill, 3)
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0042"]
        # listing it settled it: submitted and not on Xero, so back to Draft
        submitted_bill.refresh_from_db()
        assert submitted_bill.status == Bill.Status.DRAFT

    def test_leaves_out_void_bills_and_resolved_ones(
        self, api_client, auth_headers, submitted_bill, test_user_entity
    ):
        _expect(api_client, auth_headers, submitted_bill, "page2.pdf")
        _age(submitted_bill, 3)
        Bill.objects.filter(pk=submitted_bill.pk).update(status=Bill.Status.VOID)
        assert _missing(api_client, auth_headers).json() == []

    def test_a_bill_from_before_has_nothing_expected(self, api_client, auth_headers, submitted_bill, test_user_entity):
        assert _missing(api_client, auth_headers).json() == []


@pytest.mark.django_db
class TestABillWithNoFileAtAll:
    """From before the record (MBIREB-222813101226): past Draft with no file (the user, 2026-12-11)."""

    @pytest.fixture
    def fileless(self, draft_bill):
        Bill.objects.filter(pk=draft_bill.pk).update(status=Bill.Status.SUBMITTED, reference="PR-0050")
        draft_bill.refresh_from_db()
        return draft_bill

    def test_is_listed_and_goes_back_to_draft_and_stays_listed(
        self, api_client, auth_headers, fileless, test_user_entity
    ):
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0050"]
        fileless.refresh_from_db()
        assert fileless.status == Bill.Status.DRAFT
        # a draft now, still without its file: still listed
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0050"]

    def test_stops_once_a_file_is_uploaded(self, api_client, auth_headers, fileless, test_user_entity):
        _missing(api_client, auth_headers)
        _expect(api_client, auth_headers, fileless, "invoice.pdf")
        with _s3():
            assert _upload(api_client, auth_headers, fileless).status_code == 201
        assert _missing(api_client, auth_headers).json() == []

    def test_a_published_one_keeps_its_status(self, api_client, auth_headers, fileless, test_user_entity):
        Bill.objects.filter(pk=fileless.pk).update(published=Bill.PublishStatus.PUBLISHED)
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0050"]
        fileless.refresh_from_db()
        assert fileless.status == Bill.Status.SUBMITTED

    def test_a_paid_one_is_listed_and_keeps_its_status(self, api_client, auth_headers, fileless, test_user_entity):
        Bill.objects.filter(pk=fileless.pk).update(status=Bill.Status.PAID)
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0050"]
        fileless.refresh_from_db()
        assert fileless.status == Bill.Status.PAID

    def test_a_draft_never_submitted_may_have_no_file(self, api_client, auth_headers, draft_bill, test_user_entity):
        assert _missing(api_client, auth_headers).json() == []

    def test_a_deleted_file_does_not_count(self, api_client, auth_headers, fileless, test_user_entity):
        from bills.models import Attachment

        Attachment.objects.filter(pk=attach_invoice(fileless).attachment_id).update(is_deleted=True)
        assert [b["reference"] for b in _missing(api_client, auth_headers).json()] == ["PR-0050"]
