"""Safe error envelopes. Never return Pydantic input/context or raw messages."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.core.errors import ErrorResponse as ErrorResponse

from ..application.models import HEAApplicationError
from ..domain import HEAValidationError


def _response(status: int, code: str, message: str, issues=(), headers=None):
    return JSONResponse(
        status_code=status,
        headers=headers,
        content={"error": {"code": code, "message": message, "issues": list(issues)}},
    )


def install_error_handlers(application: FastAPI) -> None:
    @application.exception_handler(HEAApplicationError)
    async def application_error(request: Request, exc: HEAApplicationError):
        status = {"not_found": 404, "conflict": 409, "validation": 422}[exc.category]
        messages = {
            "RESOURCE_NOT_FOUND": "Resource was not found in this procurement.",
            "REVIEW_REVISION_CONFLICT": "Review revision has changed.",
            "PREFERENCES_REQUIRED": "Procurement preferences are required.",
            "PREFERENCE_CONFIRMATION_REQUIRED": "Confirm preferences first.",
            "DUPLICATE_VENDOR": "Select one document per vendor.",
            "REVIEW_VERIFICATION_REQUIRED": "Verify the required review notices.",
        }
        return _response(
            status,
            exc.code,
            messages.get(exc.code, "The HEA command was rejected."),
            ({"code": i.code, "field": i.field} for i in exc.issues),
        )

    @application.exception_handler(HEAValidationError)
    async def domain_error(request: Request, exc: HEAValidationError):
        return _response(
            422,
            "FINANCIAL_VALIDATION_FAILED",
            "Financial input requires correction.",
            ({"code": i.code, "field": i.field} for i in exc.issues),
        )

    @application.exception_handler(RequestValidationError)
    async def request_error(request: Request, exc: RequestValidationError):
        safe_fields = {
            "body",
            "path",
            "query",
            "p",
            "d",
            "e",
            "name",
            "number",
            "function_name",
            "procurement_id",
            "values",
            "hpb",
            "hpj",
            "knb",
            "tkdn_barang",
            "tkdn_jasa",
            "preferensi_barang",
            "preferensi_jasa",
            "expected_revision",
            "expected_preferences_revision",
            "verified_issue_ids",
            "documents",
            "document_id",
            "s",
            "vendor_id",
            "oe_document_id",
            "bid_document_id",
            "oe_group_id",
            "bid_group_id",
            "selection",
            "pairs",
            "pair_id",
            "pair_ids",
            "oe_component_id",
            "bid_component_id",
            "category",
            "oe_unit_price",
            "bid_unit_price",
            "kind",
        }
        issues = []
        for error in exc.errors():
            field = ".".join(
                str(part) if type(part) is int or part in safe_fields else "<unknown>"
                for part in error["loc"]
            )
            issues.append({"code": error["type"], "field": field})
        return _response(
            422, "REQUEST_VALIDATION_FAILED", "Request fields are invalid.", issues
        )

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        code = {404: "RESOURCE_NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(
            exc.status_code, "HTTP_ERROR"
        )
        return _response(
            exc.status_code, code, "The HTTP request was rejected.", headers=exc.headers
        )
