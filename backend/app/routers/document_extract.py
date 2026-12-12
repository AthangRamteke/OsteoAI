"""
routers/document_extract.py
=======================================================================
POST /api/extract-document

Receives one user-selected document and returns conservatively extracted
assessment candidates for review. It does not call the ML model.
=======================================================================
"""

import logging

from fastapi import APIRouter, File, HTTPException, UploadFile

from app.security import generic_error_detail, log_internal_error
from app.services.document_extractor import (
    DocumentExtractionError,
    analyze_document,
)

router = APIRouter(
    prefix="/api",
    tags=["document"],
)


@router.post("/extract-document")
async def extract_document(
    file: UploadFile = File(...)
):
    if not file.filename:
        raise HTTPException(
            status_code=400,
            detail="A document filename is required.",
        )

    try:
        content = await file.read()

        result = analyze_document(
            file.filename,
            content,
        )

        return result

    except DocumentExtractionError as exc:
        if exc.__cause__ is not None:
            # R11: keep the underlying library error server-side only.
            logging.getLogger("osteoai.document").warning(
                "Document extraction rejected (%s)", type(exc.__cause__).__name__,
                exc_info=exc.__cause__,
            )
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        ref = log_internal_error("extract_document", exc)
        raise HTTPException(
            status_code=500,
            detail=generic_error_detail("Document extraction failed.", ref),
        ) from exc

    finally:
        await file.close()