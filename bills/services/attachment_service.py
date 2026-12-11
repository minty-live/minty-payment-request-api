import logging
import os
import time
import uuid

from botocore.exceptions import ClientError
from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.http import HttpResponse
from minty_shared import images
from minty_shared.storage import StorageError, make_client, put_file

from bills.models import (
    Attachment,
    Audit,
    Bill,
    BillAttachment,
    Payment,
    PaymentAttachment,
)
from bills.services.audit_service import log_audit
from core.exceptions import BillValidationError

logger = logging.getLogger("minty-api")

# Accepted MIME types. Kept broad so common files coming from the Next.js
# uploader (images, PDFs, Word, Excel, CSV) all pass validation.
ALLOWED_TYPES = {
    # Images
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/tiff",
    "image/heic",
    "image/heif",
    "image/svg+xml",
    # Documents
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/html",
    # Spreadsheets
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "text/csv",
    "application/csv",
}

# Extension-based fallback for browsers / OS combinations that upload files
# with an empty or incorrect content_type (e.g. HEIC from iPhones, .xlsm
# spreadsheets from older Excel installs).  Maps lower-case extension → MIME.
ALLOWED_EXTENSIONS = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "heic": "image/heic",
    "heif": "image/heif",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroenabled.12",
    "csv": "text/csv",
    "html": "text/html",
    "htm": "text/html",
}

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

#: the web's minimumAttachment question, word for word
LAST_FILE_STAYS = "I need at least one attachment on a payment, so this one has to stay."

PHOTO_WONT_OPEN = "This photo can't be opened. Attach it again as a JPEG or PNG."
PHOTO_WONT_SHOW = "This photo can't be shown here."


def heic_preview(att: Attachment, data: bytes) -> HttpResponse:
    """A stored HEIC as an upright JPEG, made now and never stored, for a browser that can't draw
    HEIC (the web asks ``/preview/?as=jpeg``; the user, 2026-11-24). A photo that no longer opens
    is a 422 with ``PHOTO_WONT_SHOW``."""
    try:
        jpeg = images.to_jpeg(data)
    except images.ImageError as exc:
        logger.error("Attachment %s (HEIC) could not be made a JPEG to show: %s", att.id, exc)
        raise BillValidationError(PHOTO_WONT_SHOW) from None
    response = HttpResponse(jpeg, content_type=images.JPEG)
    filename = images.jpeg_name(att.original_name or att.stored_name or "")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


def _resolve_content_type(file: UploadedFile) -> str | None:
    """Resolve a usable content-type for an uploaded file.

    Inputs : a Django ``UploadedFile``.
    Outputs: a MIME string from ``ALLOWED_TYPES`` if either the browser-supplied
             content_type or the file extension maps to one, otherwise ``None``.

    Browsers occasionally send empty / generic content types (notably
    application/octet-stream for HEIC, .xlsm, etc.), which would otherwise
    cause valid uploads to be rejected and never reach Xero.
    """
    raw = (file.content_type or "").strip().lower()
    if raw and raw in ALLOWED_TYPES:
        return raw

    ext = os.path.splitext(file.name or "")[1].lstrip(".").lower()
    mapped = ALLOWED_EXTENSIONS.get(ext)
    if mapped:
        return mapped

    return None


def _get_s3_client():
    return make_client(
        key=settings.S3_KEY,
        secret=settings.S3_SECRET,
        region=settings.S3_REGION,
        endpoint_url=settings.S3_ENDPOINT_URL,
    )


def _upload_file_to_s3(file: UploadedFile, s3_key_prefix: str) -> dict:
    """Validate and push an uploaded file to S3: a photo compressed (``images.for_storage``; the
    user, 2026-11-26), any other file as uploaded.

    Shared by the bill and payment upload paths, which differ only in the S3 key
    prefix (passed in) and in what they do afterwards. Performs no DB writes —
    returns the kwargs for ``Attachment.objects.create`` so the caller can create
    that row inside its own transaction, exactly as before this was extracted.
    """
    # One line before any work and one after the store (the user, 2026-12-11): a worker killed
    # mid-upload on 2026-12-10 left no trace of the file or of which step was slow.
    logger.info("Upload started name=%s type=%s bytes=%s", file.name, file.content_type, file.size)
    resolved_content_type = _resolve_content_type(file)
    if resolved_content_type is None:
        raise BillValidationError(
            f"File type '{file.content_type or 'unknown'}' is not allowed"
        )

    if file.size and file.size > MAX_FILE_SIZE:
        raise BillValidationError("Files need to be under 10MB.")

    file.seek(0)
    raw = file.read()
    bytes_in = len(raw)
    started = time.monotonic()
    # B2 keeps photos compressed (the user, 2026-11-26): a JPEG, HEIC (known by its bytes, whatever
    # it was called), WebP, BMP or TIFF is stored as a JPEG of at most 2048 px named <stem>.jpg, a
    # PNG only when that is smaller; documents as uploaded. A photo that won't open is refused.
    name = file.name or ""
    resolved_content_type = images.sniff_heif(raw[:16]) or resolved_content_type
    try:
        raw, resolved_content_type, name = images.for_storage(raw, resolved_content_type, name)
    except images.ImageError as exc:
        logger.warning(
            "A %s attachment that won't open was refused (%s bytes): %s", resolved_content_type, len(raw), exc
        )
        raise BillValidationError(PHOTO_WONT_OPEN) from None
    prepared = time.monotonic()
    ext = os.path.splitext(name)[1] if name else ""
    stored_name = f"{uuid.uuid4().hex}{ext}"
    s3_key = f"{s3_key_prefix}/{stored_name}"

    try:
        stored_size = put_file(
            _get_s3_client(), settings.S3_BUCKET, s3_key, raw, content_type=resolved_content_type
        )
    except StorageError as exc:
        # chained, so the upload endpoint can log B2's own error with the bill and the file
        raise BillValidationError("I couldn't upload that file. Mind trying again?") from exc
    logger.info(
        "Upload stored key=%s type=%s bytes_in=%s bytes_stored=%s prepare_ms=%d store_ms=%d",
        s3_key,
        resolved_content_type,
        bytes_in,
        stored_size,
        (prepared - started) * 1000,
        (time.monotonic() - prepared) * 1000,
    )

    return {
        "original_name": name or "unnamed",
        "stored_name": stored_name,
        "file_path": s3_key,
        "mime_type": resolved_content_type,
        "file_size": stored_size,
        "file_extension": ext.lstrip("."),
        "storage_provider": "s3",
    }


def upload_attachment(
    bill: Bill,
    file: UploadedFile,
    user_id: str,
    attachment_role: str = "other",
) -> BillAttachment:
    attachment_fields = _upload_file_to_s3(
        file, f"attachments/{bill.entity_id}/{bill.id}"
    )

    with transaction.atomic():
        attachment = Attachment.objects.create(
            **attachment_fields,
            uploaded_by=user_id,
        )

        bill_attachment = BillAttachment.objects.create(
            bill=bill,
            attachment=attachment,
            attachment_role=attachment_role,
            created_by=user_id,
        )

    log_audit(
        bill,
        Audit.Action.ATTACHMENT_UPLOADED,
        user_id,
        f"File '{file.name}' uploaded",
    )
    logger.info(
        "Attachment uploaded bill_id=%s file=%s mime=%s",
        bill.id,
        file.name,
        attachment_fields["mime_type"],
    )
    return bill_attachment


def _delete_mapping_and_orphan(mapping, attachment, remaining_relation: str) -> None:
    """Remove a file from S3, then drop the mapping row and any orphaned Attachment.

    Shared by the bill and payment delete paths. ``remaining_relation`` names the
    reverse accessor to test for surviving mappings ("bill_attachments" or
    "payment_attachments"), so an Attachment still referenced by the *other* kind
    of mapping is never deleted. S3 failures are logged and swallowed, exactly as
    before — the DB rows go regardless.
    """
    s3 = _get_s3_client()
    try:
        s3.delete_object(Bucket=settings.S3_BUCKET, Key=attachment.file_path)
    except ClientError as e:
        logger.warning("S3 delete failed (proceeding): %s", e)

    with transaction.atomic():
        mapping.delete()
        if not getattr(attachment, remaining_relation).exists():
            attachment.delete()


def delete_attachment(bill: Bill, bill_attachment_id: str, user_id: str) -> str:
    """Delete a bill attachment from S3 and the database.

    Returns the xero_attachment_id that was on the deleted row (empty string if none),
    so the caller can remove the file from Xero while the token is still in scope.
    """
    try:
        bill_attachment = bill.bill_attachments.select_related("attachment").get(
            id=bill_attachment_id,
        )
    except BillAttachment.DoesNotExist:
        raise BillValidationError("I couldn't find that attachment on this bill.")
    # A request past draft keeps at least one file (the user, 2026-12-11) - the web's
    # minimumAttachment question, now kept on the server too.
    if bill.status != Bill.Status.DRAFT and not (
        bill.bill_attachments.filter(attachment__is_deleted=False).exclude(id=bill_attachment.id).exists()
    ):
        raise BillValidationError(LAST_FILE_STAYS)

    attachment = bill_attachment.attachment
    # Capture before the row is deleted.
    xero_attachment_id = bill_attachment.xero_attachment_id or ""

    _delete_mapping_and_orphan(bill_attachment, attachment, "bill_attachments")

    log_audit(
        bill,
        Audit.Action.ATTACHMENT_DELETED,
        user_id,
        f"Attachment '{attachment.original_name}' removed",
    )
    logger.info(
        "Attachment deleted bill_id=%s attachment_id=%s xero_attachment_id=%s by user=%s",
        bill.id,
        bill_attachment_id,
        xero_attachment_id or "none",
        user_id,
    )
    return xero_attachment_id


def serialize_attachment(attachment: Attachment) -> dict:
    """Return a dict matching AttachmentOut, including a presigned S3 download URL.

    Used by both bill and payment API serializers so the shape stays consistent.
    A link that can't be made is logged and sent as ``""`` (the web draws "couldn't load" for
    it), so one bad file never fails the whole bill.
    """
    try:
        download_url = generate_presigned_download_url(attachment)
    except Exception:
        logger.exception("Download link failed attachment=%s key=%s", attachment.id, attachment.file_path)
        download_url = ""
    return {
        "id": str(attachment.id),
        "original_name": attachment.original_name,
        "mime_type": attachment.mime_type,
        "file_size": attachment.file_size,
        "file_extension": attachment.file_extension,
        "storage_provider": attachment.storage_provider,
        "created_at": attachment.created_at,
        "download_url": download_url,
    }


def generate_presigned_download_url(
    attachment: Attachment, expires_in: int = 900
) -> str:
    """Generate a presigned S3 URL for downloading an attachment (default 15 min)."""

    s3 = _get_s3_client()
    try:
        url = s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": settings.S3_BUCKET,
                "Key": attachment.file_path,
                "ResponseContentDisposition": f'inline; filename="{attachment.original_name}"',
                "ResponseContentType": attachment.mime_type
                or "application/octet-stream",
            },
            ExpiresIn=expires_in,
        )
        return url
    except ClientError as e:
        logger.error("Presigned URL generation failed attachment=%s: %s", attachment.id, e)
        raise BillValidationError("I couldn't prepare that download. Mind trying again?")


# ═══════════════════════════════════════════════════════════════════════════
# PAYMENT ATTACHMENTS
# ═══════════════════════════════════════════════════════════════════════════


def upload_payment_attachment(
    payment: Payment,
    file: UploadedFile,
    user_id: str,
    attachment_role: str = "other",
) -> PaymentAttachment:
    allowed_roles = {r.value for r in PaymentAttachment.AttachmentRole}
    if attachment_role not in allowed_roles:
        raise BillValidationError(
            f"Invalid attachment_role '{attachment_role}'. "
            f"Allowed: {', '.join(sorted(allowed_roles))}."
        )

    attachment_fields = _upload_file_to_s3(
        file, f"attachments/payments/{payment.bill_id}/{payment.id}"
    )

    with transaction.atomic():
        attachment = Attachment.objects.create(
            **attachment_fields,
            uploaded_by=user_id,
        )

        payment_attachment = PaymentAttachment.objects.create(
            payment=payment,
            attachment=attachment,
            attachment_role=attachment_role,
            created_by=user_id,
        )

    logger.info(
        "Payment attachment uploaded payment_id=%s file=%s mime=%s",
        payment.id,
        file.name,
        attachment_fields["mime_type"],
    )
    return payment_attachment


def delete_payment_attachment(
    payment: Payment, payment_attachment_id: str, user_id: str
):
    try:
        pa = payment.payment_attachments.select_related("attachment").get(
            id=payment_attachment_id,
        )
    except PaymentAttachment.DoesNotExist:
        raise BillValidationError("I couldn't find that attachment on this payment.")

    attachment = pa.attachment

    _delete_mapping_and_orphan(pa, attachment, "payment_attachments")

    logger.info(
        "Payment attachment deleted payment_id=%s attachment_id=%s by user=%s",
        payment.id,
        payment_attachment_id,
        user_id,
    )
