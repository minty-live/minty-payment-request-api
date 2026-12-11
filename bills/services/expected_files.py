"""Files a save is about to upload, and whether they all arrived (the user, 2026-12-11).

Kept in the bill's history (``bill_audit``), not in a table of its own (no schema change, the
user's choice): before uploading, the web records one ``attachment_expected`` entry per file
(``File 'a.pdf' expected``); each upload that lands writes the usual ``attachment_uploaded``
(``File 'a.pdf' uploaded``) and each one that fails ``attachment_upload_failed``.

A bill is **missing attachments** when, counted from its first expected entry, fewer files were
uploaded than expected, and either an upload failed or the newest expectation is
``GRACE`` old (the browser closed before sending). It is resolved when enough files upload again
- a re-upload counts whatever it is called; recording a re-upload adds expectations only beyond
what is still outstanding.

A bill that is past Draft (not void) with **no file at all** is missing attachments too (the
user, 2026-12-11) - one from before this record, like MBIREB-222813101226 - and stays so after it
is moved back to Draft, until a file is uploaded. A draft never submitted may have no file.

A bill missing attachments that is submitted or returned and not published to Xero goes back to
Draft; a published, partially paid or paid bill keeps its status (Xero stays as it is), and
submit and publish are refused until the files are back.
"""

import logging
from datetime import timedelta

from django.db.models import Count, Exists, F, Max, OuterRef, Q, Subquery
from django.utils import timezone

from bills.models import Audit, Bill, BillAttachment
from bills.services.audit_service import log_audit

logger = logging.getLogger("minty-api")

GRACE = timedelta(minutes=2)
EXPECTED = Audit.Action.ATTACHMENT_EXPECTED
FAILED = Audit.Action.ATTACHMENT_UPLOAD_FAILED
UPLOADED = Audit.Action.ATTACHMENT_UPLOADED
MISSING = "Some attachments didn't upload. Upload them again, then try once more."
BACK_TO_DRAFT = "Back to draft: some attachments didn't upload"


def _with_file_counts(bills):
    """Annotate ``expected``, ``uploaded`` (invoice uploads since the first expectation),
    ``failed`` (failures since then) and ``last_expected_at``. Bills never expected anything
    get ``first_expected_at`` NULL."""
    first = (
        Audit.objects.filter(bill=OuterRef("pk"), action=EXPECTED)
        .order_by("created_at")
        .values("created_at")[:1]
    )
    since = Q(audits__created_at__gte=F("first_expected_at"))
    return bills.annotate(first_expected_at=Subquery(first)).annotate(
        expected=Count("audits", filter=Q(audits__action=EXPECTED), distinct=True),
        uploaded=Count(
            "audits",
            # bank-slip entries share the action; an invoice file's says "File '…' uploaded"
            filter=since & Q(audits__action=UPLOADED, audits__detail__startswith="File '"),
            distinct=True,
        ),
        failed=Count("audits", filter=since & Q(audits__action=FAILED), distinct=True),
        last_expected_at=Max("audits__created_at", filter=Q(audits__action=EXPECTED)),
    )


def _is_missing(row, now) -> bool:
    return row.expected > row.uploaded and (
        row.failed > 0 or now - row.last_expected_at >= GRACE
    )


def _without_file(bills):
    """Bills (not void) with no undeleted file that are past Draft, or were sent back to it."""
    has_file = BillAttachment.objects.filter(bill=OuterRef("pk"), attachment__is_deleted=False)
    sent_back = Audit.objects.filter(
        bill=OuterRef("pk"), action=Audit.Action.STATUS_CHANGED, detail__startswith=BACK_TO_DRAFT
    )
    return (
        bills.exclude(status=Bill.Status.VOID)
        .filter(~Exists(has_file))
        .filter(~Q(status=Bill.Status.DRAFT) | Exists(sent_back))
    )


def outstanding(bill: Bill) -> int:
    """Files expected and not (yet) uploaded, missing or still on their way."""
    row = _with_file_counts(Bill.objects.filter(pk=bill.pk)).get()
    return max(0, row.expected - row.uploaded)


def is_missing(bill: Bill) -> bool:
    row = _with_file_counts(Bill.objects.filter(pk=bill.pk)).get()
    return _is_missing(row, timezone.now()) or _without_file(Bill.objects.filter(pk=bill.pk)).exists()


def expect_files(bill: Bill, names: list[str], user_id: str) -> int:
    """Record the files a save is about to upload; files re-sent for ones still outstanding
    add nothing. Returns how many expectations were written."""
    new = names[outstanding(bill):]
    for name in new:
        log_audit(bill, EXPECTED, user_id, f"File '{name}' expected")
    return len(new)


def record_upload_failure(bill: Bill, name: str, error: str, user_id: str) -> None:
    """One upload failed: logged with its bill, name and error; the bill settles at once."""
    logger.error("Upload failed bill=%s name=%s error=%s", bill.id, name, error)
    log_audit(bill, FAILED, user_id, f"File '{name}' didn't upload")
    settle(bill)


def settle(bill: Bill) -> bool:
    """A bill missing attachments that is submitted or returned and not on Xero goes back to
    Draft. Returns whether it moved."""
    if bill.status not in (Bill.Status.SUBMITTED, Bill.Status.RETURNED):
        return False
    if bill.published == Bill.PublishStatus.PUBLISHED or not is_missing(bill):
        return False
    previous = bill.status
    Bill.objects.filter(pk=bill.pk).update(status=Bill.Status.DRAFT)
    bill.status = Bill.Status.DRAFT
    log_audit(bill, Audit.Action.STATUS_CHANGED, None, f"{BACK_TO_DRAFT} (was {previous})")
    logger.warning("Bill back to draft, attachments missing bill=%s was=%s", bill.id, previous)
    return True


def missing_for_entity(entity_id) -> list[Bill]:
    """The entity's bills (not void) missing attachments, each settled first. Two queries to
    find them (files that didn't arrive; no file at all); only the few found are settled."""
    now = timezone.now()
    company = Bill.objects.filter(entity_id=entity_id)
    rows = _with_file_counts(company.exclude(status=Bill.Status.VOID)).filter(
        first_expected_at__isnull=False, expected__gt=F("uploaded")
    )
    found = {row.id: row for row in rows if _is_missing(row, now)}
    for bill in _without_file(company):
        found.setdefault(bill.id, bill)
    ordered = sorted(found.values(), key=lambda b: b.created_at)
    for bill in ordered:
        settle(bill)
    return ordered
