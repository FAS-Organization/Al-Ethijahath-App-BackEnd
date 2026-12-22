"""Report PDF failures after the issuing/approval transaction has rolled back."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import logging

from django.db import transaction
from django.utils import timezone

from .commercial_alerts import email_failure, failure

logger = logging.getLogger(__name__)
_boundary = ContextVar("staff_publication_boundary", default=False)


def safely(callback, *args):
    # Do not undo a mail attempt, or mask the original PDF exception, if
    # notification storage itself is unavailable.
    try:
        with transaction.atomic():
            callback(*args)
    except Exception:
        logger.exception("Unable to save an operational alert")


def mail_result(row):
    if getattr(row, "attempt_count", getattr(row, "attempts", 0)) >= 5:
        safely(email_failure, row)


@contextmanager
def generating(source, region_id, kind):
    """Only tag failures in document preparation, rendering or storage."""
    try:
        yield
    except Exception as exc:
        exc.staff_document_failure = (source, region_id, kind)
        raise


def report_failures(fn):
    # Place outside @transaction.atomic. A nested publish() must wait for
    # the enclosing issue/submit/approval operation to unwind.
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _boundary.get():
            return fn(*args, **kwargs)
        token = _boundary.set(True)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            details = getattr(exc, "staff_document_failure", None)
            if details:
                source, region_id, kind = details
                # Never include exception text, paths, signatures or email addresses.
                key = f"pdf:{kind}:{source.pk}:{timezone.now().date()}"
                safely(failure, source, region_id, "document_failed", key,
                       f"Document generation failed · {kind}",
                       f"Source #{source.pk}. Check the document template, source and storage before retrying.")
            raise
        finally:
            _boundary.reset(token)
    return wrapper
