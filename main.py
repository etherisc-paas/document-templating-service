import base64
import json
import logging
import os
import tempfile
import traceback
from typing import Any, Dict, List, Optional

import aiofiles
import requests
from docx.opc.exceptions import PackageNotFoundError
from docx.shared import Mm
from docxtpl import DocxTemplate, InlineImage
from fastapi import Body, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from jinja2 import (
    ChainableUndefined,
    StrictUndefined,
    TemplateNotFound,
    TemplateRuntimeError,
    TemplateSyntaxError,
    Undefined,
    UndefinedError,
)
from jinja2.exceptions import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment
from pydantic import BaseModel, Json

from models.schemas import LintOptions, LintResponseFormat, LintResult
from services.docx_linter import DocxJinjaLinterService
from services.markdown_formatter import create_lint_report_markdown
from starlette.background import BackgroundTask

import isolation
from isolation import run_isolated
from scratch import new_request_dir, remove_dir, sweep
from security import AuthAndLimitsMiddleware
from utils import get_env

# Re-exported: these live in core.py (no web framework) so that the isolated worker can import them quickly.
from core import (  # noqa: F401
    logger,
    DictToObject,
    build_jinja_env,
    convert_dict_to_object,
    SilentChainableUndefined,
    DebugChainableUndefined,
    PropertyMissingChainableUndefined,
    SilentUndefined,
    DocumentProcessingError,
    TemplateProcessingError,
    FileProcessingError,
    ImageData,
    handle_template_error,
    process_base64_image,
    process_images,
    linter_service,
    _error_payload,
    render_document,
    lint_document_job,
)

# Upload limit for templates (SC-U04); the request-level limit in security.py is slightly higher to leave room for the JSON data.
MAX_UPLOAD_BYTES = int(float(os.environ.get('MAX_UPLOAD_MB', '25')) * 1024 * 1024)

# Configure logging
logging.basicConfig(level=logging.INFO)

# Utility class to convert dictionaries to objects with dot notation







# Custom Undefined classes based on ChainableUndefined for graceful variable handling







# Legacy classes for backward compatibility (now deprecated)




class DebugUndefined(Undefined):
    """
    An undefined that outputs a clear message showing the missing variable name.
    This helps identify which variables are missing in the template.
    """

    def __str__(self):
        if self._undefined_name:
            return '[Missing variable: %s]' % self._undefined_name
        return '[Missing variable: undefined]'

    def __unicode__(self):
        if self._undefined_name:
            return u'[Missing variable: %s]' % self._undefined_name
        return u'[Missing variable: undefined]'

    def __bool__(self):
        return False

    def __nonzero__(self):  # Python 2 compatibility
        return False

    def __getattr__(self, name):
        # For nested attributes, show the full path
        if self._undefined_name:
            full_name = f"{self._undefined_name}.{name}"
        else:
            full_name = name
        return self.__class__(name=full_name)

    def __getitem__(self, name):
        # For dictionary access, show the full path
        if self._undefined_name:
            full_name = f"{self._undefined_name}[{name}]"
        else:
            full_name = f"[{name}]"
        return self.__class__(name=full_name)


class PropertyMissingUndefined(Undefined):
    """
    An undefined that outputs '<property missing in json>' for missing variables.
    This provides a clear indication that a property is missing from the JSON data.
    """

    def __str__(self):
        return '<property missing in json>'

    def __unicode__(self):
        return u'<property missing in json>'

    def __bool__(self):
        return False

    def __nonzero__(self):  # Python 2 compatibility
        return False

    def __getattr__(self, name):
        # For nested attributes, still return PropertyMissingUndefined
        if self._undefined_name:
            full_name = f"{self._undefined_name}.{name}"
        else:
            full_name = name
        return self.__class__(name=full_name)

    def __getitem__(self, name):
        # For dictionary access, still return PropertyMissingUndefined
        if self._undefined_name:
            full_name = f"{self._undefined_name}[{name}]"
        else:
            full_name = f"[{name}]"
        return self.__class__(name=full_name)

# Custom exception classes for structured error handling








class PDFConversionError(DocumentProcessingError):
    """Errors related to PDF conversion"""
    pass


# Pydantic models for API request/response


# Import linter service and models




def create_error_response(error: DocumentProcessingError, status_code: int = 500) -> JSONResponse:
    """Create a structured error response"""
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "error",
            "error_type": error.error_type,
            "message": error.message,
            "details": error.details
        }
    )



# Image processing functions






app = FastAPI(
    title="Document Template Processing Service",
    description="""
        This is the documentation of the REST API exposed by the document template processing microservice.
        This will allow you to inject data in a specific word document template and get the pdf format as a result. 🚀🚀🚀
        
        New features:
        - DocX Jinja Template Linting: Validate Jinja2 syntax in Word documents
    """,
    version="1.3.0",
    docs_url=None, redoc_url=None, openapi_url=None,  # SC-B09: no anonymous API documentation
)
app.add_middleware(AuthAndLimitsMiddleware)


@app.on_event("startup")
async def _start_isolation_worker():
    """Start the pre-warmed worker now, so the first document does not wait for it (failure is not fatal: jobs fall back to a new process)."""
    await isolation.start()


@app.on_event("shutdown")
async def _stop_isolation_worker():
    isolation.shutdown()


SERVICE_STATUS = {'status': 'Service is healthy !'}


@app.get('/')
async def livenessprobe():
    sweep()
    return SERVICE_STATUS


@app.get('/health-check')
async def healthcheck():
    sweep()
    return SERVICE_STATUS


@app.get('/version')
async def get_version():
    """Get the current version of the service"""
    return {
        "version": "1.8.1",
        "features": {
            "missing_fields_handling": True,
            "chainable_undefined_support": True,
            "undefined_behavior_options": ["silent", "debug", "strict", "property_missing"],
            "default_undefined_behavior": "silent",
            "chained_access_support": True,
            "json_property_validation": True
        },
        "build_info": {
            "python_version": "3.12",
            "release_date": "2025-10-06"
        }
    }


@app.post('/api/v1/lint-docx-template')
async def lint_docx_template(
    document: UploadFile = File(...,
                                description="DocX file containing Jinja2 template to lint"),
    options: LintOptions = Body(default=LintOptions(
    ), description="Linting configuration options")
):
    """
    Lint a DocX file containing Jinja2 templates for syntax errors and structural issues.

    This endpoint validates:
    - Jinja2 syntax correctness
    - Matching tag pairs (if/endif, for/endfor, etc.)
    - Template structure and nesting
    - Code quality and best practices

    Response formats:
    - PDF (default): Professional linting report as PDF document
    - JSON (optional): Structured data for programmatic use

    Set options.response_format = "json" for JSON response.
    """
    try:
        # Input validation
        if not document or not document.filename or document.filename == '':
            error = FileProcessingError(
                message="No file provided or filename is empty",
                error_type="missing_file",
                details={"requirement": "A valid .docx file must be uploaded"}
            )
            return create_error_response(error, 400)

        if not document.filename.lower().endswith('.docx'):
            error = FileProcessingError(
                message="Invalid file type. Only .docx files are supported for linting",
                error_type="invalid_file_type",
                details={
                    "provided_filename": document.filename,
                    "supported_types": [".docx"],
                    "requirement": "Upload a Microsoft Word .docx file containing Jinja2 templates"
                }
            )
            return create_error_response(error, 400)

        # Check file size (reasonable limit for linting)
        file_content = await document.read()
        file_size = len(file_content)

        if file_size > 10 * 1024 * 1024:  # 10MB limit for linting
            error = FileProcessingError(
                message="File too large for linting. Maximum size is 10MB",
                error_type="file_too_large",
                details={
                    "max_size_mb": 10,
                    "file_size_bytes": file_size,
                    "suggestion": "Try linting smaller sections of the document"
                }
            )
            return create_error_response(error, 400)

        if file_size == 0:
            error = FileProcessingError(
                message="Uploaded file is empty",
                error_type="empty_file",
                details={"requirement": "File must contain content to lint"}
            )
            return create_error_response(error, 400)

        logger.info(
            f"Starting linting process for {document.filename} ({file_size} bytes)")

        # Perform linting
        lint_result = await lint_isolated(
            file_content=file_content,
            filename=document.filename,
            options=options
        )

        logger.info(f"Linting completed for {document.filename}: "
                    f"{lint_result.summary.total_errors} errors, "
                    f"{lint_result.summary.total_warnings} warnings")

        # Return response based on requested format
        if options.response_format == LintResponseFormat.JSON:
            return lint_result
        else:
            # Generate PDF report
            return await _generate_lint_pdf_report(lint_result, document.filename)

    except FileProcessingError as e:
        logger.error(f"File processing error during linting: {e.message}")
        return create_error_response(e, 400)

    except Exception as e:
        logger.error(f"Unexpected error during linting: {str(e)}")
        logger.error(traceback.format_exc())

        error = DocumentProcessingError(
            message=f"An unexpected error occurred during linting: {str(e)}",
            error_type="linting_error",
            details={
                "filename": document.filename if document else "unknown",
                "error": str(e),
                "error_class": type(e).__name__
            }
        )
        return create_error_response(error, 500)


async def _generate_lint_pdf_report(lint_result: LintResult, document_name: str, template_data=None) -> FileResponse:
    """
    Generate a PDF report from linting results.

    Args:
        lint_result: The linting results
        document_name: Name of the original document

    Returns:
        FileResponse with the PDF report
    """
    try:
        # Create markdown report
        markdown_content = create_lint_report_markdown(
            lint_result, document_name, template_data)

        # Per-request scratch directory (removed after the response is sent, or on error)
        report_dir = new_request_dir()

        # Create temporary markdown file and HTML wrapper for Gotenberg
        import tempfile

        # Create markdown file
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False, dir=report_dir) as md_file:
            md_file.write(markdown_content)
            md_file_path = md_file.name
            md_filename = os.path.basename(md_file_path)

        # Create HTML wrapper file for Gotenberg markdown conversion
        html_wrapper = f'''<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>DocX Template Linting Report</title>
    <style>
      body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 40px; }}
      table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
      th, td {{ border: 1px solid #ddd; padding: 12px; text-align: left; }}
      th {{ background-color: #f5f5f5; }}
      code {{ background-color: #f5f5f5; padding: 2px 4px; border-radius: 3px; }}
      pre {{ background-color: #f5f5f5; padding: 15px; border-radius: 5px; overflow-x: auto; }}
      .page-break {{ page-break-before: always; }}
    </style>
  </head>
  <body>
    {{{{ toHTML "{md_filename}" }}}}
  </body>
</html>'''

        with tempfile.NamedTemporaryFile(mode='w', suffix='.html', delete=False, dir=report_dir) as html_file:
            html_file.write(html_wrapper)
            html_file_path = html_file.name

        # Generate PDF filename
        base_name = os.path.splitext(document_name)[0]
        pdf_filename = f"{base_name}_lint_report.pdf"
        pdf_file_path = f"{report_dir}/{pdf_filename}"

        # Convert to PDF using Gotenberg
        gotenberg_url = get_env('GOTENBERG_API_URL')
        if not gotenberg_url:
            raise PDFConversionError(
                message="Gotenberg service URL not configured",
                error_type="gotenberg_not_configured",
                details={"env_var": "GOTENBERG_API_URL"}
            )

        resource_url = f'{gotenberg_url}/forms/chromium/convert/markdown'

        logger.info(
            f"Converting lint report to PDF via Gotenberg: {resource_url}")
        logger.debug(
            f"Markdown content length: {len(markdown_content)} characters")

        # Send both HTML wrapper and markdown file to Gotenberg
        with open(html_file_path, 'rb') as html_file, open(md_file_path, 'rb') as md_file:
            files = [
                ('files', ('index.html', html_file, 'text/html')),
                ('files', (md_filename, md_file, 'text/markdown'))
            ]

            # Make request to Gotenberg with timeout
            response = requests.post(
                url=resource_url,
                files=files,
                timeout=30  # 30 second timeout for reports
            )

        # Check Gotenberg response
        if response.status_code != 200:
            error_details = {
                "gotenberg_url": resource_url,
                "status_code": response.status_code,
                "response_headers": dict(response.headers)
            }

            # Try to extract error message from response
            try:
                if response.headers.get('content-type', '').startswith('application/json'):
                    error_data = response.json()
                    error_details["error_data"] = error_data
                else:
                    error_details["response_text"] = response.text[:500]
            except:
                error_details["response_text"] = response.text[:
                                                               500] if response.text else "No response text"

            raise PDFConversionError(
                message=f"Gotenberg linting report conversion failed with status {response.status_code}",
                error_type="gotenberg_conversion_failed",
                details=error_details
            )

        # Validate response content
        if not response.content or not response.content.startswith(b'%PDF'):
            raise PDFConversionError(
                message="Gotenberg returned invalid PDF for linting report",
                error_type="invalid_pdf_response",
                details={
                    "gotenberg_url": resource_url,
                    "content_type": response.headers.get('content-type'),
                    "content_start": response.content[:100].decode('utf-8', errors='ignore') if response.content else "Empty"
                }
            )

        # Save PDF response
        async with aiofiles.open(pdf_file_path, 'wb') as out_file:
            await out_file.write(response.content)

        logger.info(
            f"Lint report PDF generated successfully: {pdf_file_path} ({len(response.content)} bytes)")

        # Clean up temporary files
        try:
            os.unlink(md_file_path)
            os.unlink(html_file_path)
        except:
            pass

        # Return PDF file
        return FileResponse(
            pdf_file_path,
            media_type='application/pdf',
            filename=pdf_filename,
            background=BackgroundTask(remove_dir, report_dir)
        )

    except Exception as e:
        # Clean up files on error
        try:
            if 'md_file_path' in locals() and os.path.exists(md_file_path):
                os.unlink(md_file_path)
            if 'html_file_path' in locals() and os.path.exists(html_file_path):
                os.unlink(html_file_path)
            if 'pdf_file_path' in locals() and os.path.exists(pdf_file_path):
                os.unlink(pdf_file_path)
            if 'report_dir' in locals():
                remove_dir(report_dir)
        except:
            pass

        logger.error(f"Failed to generate lint report PDF: {str(e)}")

        # Return JSON fallback if PDF generation fails (200 OK with error details)
        return JSONResponse(
            status_code=200,
            content={
                "status": "pdf_generation_failed",
                "message": f"Could not generate PDF report: {str(e)}",
                "fallback_data": {
                    "success": lint_result.success,
                    "errors": [
                        {
                            "line_number": error.line_number,
                            "error_type": error.error_type,
                            "message": error.message,
                            "suggestion": error.suggestion
                        }
                        for error in lint_result.errors
                    ],
                    "summary": {
                        "total_errors": lint_result.summary.total_errors,
                        "total_warnings": lint_result.summary.total_warnings,
                        "completeness_score": lint_result.summary.completeness_score
                    }
                }
            }
        )


def validate_json_property_names(data: dict, path: str = "") -> List[str]:
    """
    Recursively validate JSON property names for invalid characters (dashes).
    Returns a list of property paths that contain dashes.
    """
    invalid_properties = []

    if isinstance(data, dict):
        for key, value in data.items():
            current_path = f"{path}.{key}" if path else key

            # Check if the current key contains dashes
            if '-' in key:
                invalid_properties.append(current_path)

            # Recursively check nested objects
            if isinstance(value, (dict, list)):
                invalid_properties.extend(
                    validate_json_property_names(value, current_path))

    elif isinstance(data, list):
        for i, item in enumerate(data):
            current_path = f"{path}[{i}]"
            if isinstance(item, (dict, list)):
                invalid_properties.extend(
                    validate_json_property_names(item, current_path))

    return invalid_properties








async def lint_isolated(file_content: bytes, filename: str, options) -> LintResult:
    outcome = await run_isolated({
        "kind": "lint", "content_b64": base64.b64encode(file_content).decode(), "filename": filename,
        "options": options.model_dump(mode="json") if options is not None else None,
    })
    if not outcome.get("ok"):
        raise RuntimeError(f"linting {outcome.get('kind', 'failed')}")
    return LintResult.model_validate(outcome["result"])


@app.post('/api/v1/process-template-document')
async def process_document_template(
    file: UploadFile = File(...),
    data: Json = Body(...),
    undefined_behavior: Optional[str] = Body(None),
    images: Optional[Json] = Body(None),
    linter_options: Optional[Json] = Body(None)
):
    """
    Process a Word document template with data injection and convert to PDF.

    Parameters:
    - file: Word document template (.docx file)
    - data: JSON object with template data for variable substitution
    - undefined_behavior: Optional behavior for missing fields ("silent", "debug", "strict", "property_missing")
    - images: Optional JSON object with base64 encoded images
    - linter_options: Optional JSON object with template validation settings

    Features:
    - Graceful missing fields handling (configurable behavior)
    - Inline image support via base64 encoded PNGs
    - Integrated template linting and validation
    - Comprehensive error reporting
    - PDF conversion with Gotenberg

    Processing stages:
    1. File validation and upload
    2. Template linting and syntax validation
    3. Data injection with configurable undefined variable handling
    4. Image processing (when images provided)
    5. PDF conversion with Gotenberg
    """
    file_path = None
    pdf_file_path = None
    work_dir = None
    keep_dir = False

    try:
        # Input validation
        if not file or not file.filename or file.filename == '':
            error = FileProcessingError(
                message="No file provided or filename is empty",
                error_type="missing_file",
                details={"requirement": "A valid .docx file must be uploaded"}
            )
            return create_error_response(error, 400)

        if not file.filename.lower().endswith('.docx'):
            error = FileProcessingError(
                message="Invalid file type. Only .docx files are supported",
                error_type="invalid_file_type",
                details={
                    "provided_filename": file.filename,
                    "supported_types": [".docx"],
                    "requirement": "Upload a Microsoft Word .docx file"
                }
            )
            return create_error_response(error, 400)

        # Clean parameter processing
        template_data = data
        images_data = images
        api_undefined_behavior = undefined_behavior
        api_linter_options = linter_options

        # Validate JSON property names for dashes
        invalid_properties = validate_json_property_names(template_data)
        if invalid_properties:
            error = TemplateProcessingError(
                message="Invalid property names detected. Property names cannot contain dashes (-) as they are interpreted as subtraction operators in Jinja2 templates.",
                error_type="invalid_property_names",
                details={
                    "invalid_properties": invalid_properties,
                    "count": len(invalid_properties),
                    "suggestion": "Replace dashes with underscores in property names (e.g., 'excess-rain-flooding' → 'excess_rain_flooding')"
                }
            )
            return create_error_response(error, 400)

        logger.info(
            f"Processing template with {len(template_data) if isinstance(template_data, dict) else 'non-dict'} data keys and {len(images_data or {})} images")

        if template_data is None or (isinstance(template_data, (list, dict)) and len(template_data) == 0):
            error = TemplateProcessingError(
                message="No template data provided",
                error_type="missing_template_data",
                details={
                    "requirement": "Provide JSON data for template variable injection",
                    "example": '{"name": "John", "company": "Acme Corp"}'
                }
            )
            return create_error_response(error, 400)

        # Validate that template_data is JSON serializable
        try:
            json.dumps(template_data)
        except (TypeError, ValueError) as e:
            error = TemplateProcessingError(
                message=f"Invalid template data: {str(e)}",
                error_type="invalid_json_data",
                details={
                    "json_error": str(e),
                    "data_type": type(template_data).__name__,
                    "suggestion": "Ensure all data values are JSON serializable (strings, numbers, booleans, lists, dicts)"
                }
            )
            return create_error_response(error, 400)

        # Setup file paths
        sanitized_filename = "".join(
            c for c in file.filename if c.isalnum() or c in '._-')
        base_name = os.path.splitext(sanitized_filename)[0]
        work_dir = new_request_dir()  # SC-U04: per-request scratch, removed in `finally` or after the response
        file_path = f'{work_dir}/{sanitized_filename}'
        pdf_file_path = f'{work_dir}/{base_name}.pdf'

        # Stage 1: File Upload and Validation
        try:
            # Check file size (optional limit)
            file_size = 0
            async with aiofiles.open(file_path, 'wb') as out_file:
                while chunk := await file.read(1024):
                    file_size += len(chunk)
                    if file_size > MAX_UPLOAD_BYTES:
                        raise FileProcessingError(
                            message=f"File too large. Maximum size is {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
                            error_type="file_too_large",
                            details={"max_size_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                                     "file_size_bytes": file_size}
                        )
                    await out_file.write(chunk)

            logger.info(f"File uploaded successfully: {file_size} bytes")

        except IOError as e:
            error = FileProcessingError(
                message=f"Failed to save uploaded file: {str(e)}",
                error_type="file_save_error",
                details={
                    "file_path": file_path,
                    "io_error": str(e)
                }
            )
            return create_error_response(error, 500)

        # Stage 1.5: Template Linting (Pre-validation)
        try:
            # Configure linting options - strict by default
            if api_linter_options is not None:
                linter_options = api_linter_options
                logger.info("Using API-provided linter options")
            else:
                # Default to strict linting
                linter_options = LintOptions(
                    verbose=False,
                    check_undefined_vars=True,
                    max_line_length=200,
                    fail_on_warnings=False,  # Only fail on errors, not warnings
                    check_tag_matching=True,
                    check_nested_structure=True
                )
                logger.info("Using default strict linter options")

            # Read file content for linting
            with open(file_path, 'rb') as f:
                file_content = f.read()

            # Perform linting
            logger.info(f"Starting template validation for {file.filename}")
            lint_result = await lint_isolated(
                file_content=file_content,
                filename=file.filename,
                options=linter_options
            )

            # Check linting results
            if not lint_result.success:
                logger.warning(
                    f"Template validation failed: {lint_result.summary.total_errors} errors found")

                # Clean up uploaded file before returning error
                if os.path.exists(file_path):
                    os.remove(file_path)

                # Return linting error report based on format preference
                # Check if user explicitly requested JSON format via linter options
                if api_linter_options and api_linter_options.response_format == LintResponseFormat.JSON:
                    # Return JSON error response (200 OK with linting results)
                    return JSONResponse(
                        status_code=200,
                        content={
                            "status": "template_validation_failed",
                            "message": f"Template validation failed with {lint_result.summary.total_errors} errors",
                            "linting_results": {
                                "success": lint_result.success,
                                "errors": [
                                    {
                                        "line_number": error.line_number,
                                        "column": error.column,
                                        "error_type": error.error_type,
                                        "message": error.message,
                                        "context": error.context,
                                        "tag_name": error.tag_name,
                                        "suggestion": error.suggestion
                                    }
                                    for error in lint_result.errors
                                ],
                                "warnings": [
                                    {
                                        "line_number": warning.line_number,
                                        "warning_type": warning.warning_type,
                                        "message": warning.message,
                                        "suggestion": warning.suggestion
                                    }
                                    for warning in lint_result.warnings
                                ],
                                "summary": {
                                    "total_errors": lint_result.summary.total_errors,
                                    "total_warnings": lint_result.summary.total_warnings,
                                    "template_size": lint_result.summary.template_size,
                                    "lines_count": lint_result.summary.lines_count,
                                    "jinja_tags_count": lint_result.summary.jinja_tags_count,
                                    "completeness_score": lint_result.summary.completeness_score,
                                    "processing_time_ms": lint_result.summary.processing_time_ms
                                },
                                "template_preview": lint_result.template_preview
                            }
                        }
                    )
                else:
                    # Return PDF error report (default behavior, 200 OK)
                    logger.info(
                        f"Generating PDF error report for failed template validation")
                    # Use the template_data that was already extracted earlier in the function
                    return await _generate_lint_pdf_report(lint_result, file.filename, template_data)
            else:
                logger.info(
                    f"Template validation passed: {lint_result.summary.completeness_score:.1f}% completeness score")
                if lint_result.warnings:
                    logger.info(
                        f"Template has {lint_result.summary.total_warnings} warnings (non-blocking)")

        except Exception as e:
            logger.error(f"Template linting failed: {str(e)}")
            logger.error(f"Linting error traceback: {traceback.format_exc()}")

            # Clean up uploaded file
            if os.path.exists(file_path):
                os.remove(file_path)

            # For linting failures, return JSON error response as fallback
            return JSONResponse(
                status_code=200,
                content={
                    "status": "linting_service_error",
                    "message": f"Template linting service failed: {str(e)}",
                    "error_type": "linting_service_error",
                    "details": {
                        "filename": file.filename,
                        "linting_error": str(e),
                        "suggestion": "The template likely has validation errors. Check template syntax and try again."
                    }
                }
            )

        # Stages 2-4 (load, render, save) run in an isolated worker: the template is attacker-influenced code (SC-U04/U05).
        outcome = await run_isolated({
            "kind": "render", "file_path": file_path, "filename": file.filename, "data": template_data,
            "images": images_data, "undefined_behavior": api_undefined_behavior,
        })
        if not outcome.get("ok"):
            if outcome.get("kind") == "timeout":
                return create_error_response(TemplateProcessingError(
                    message="Template processing exceeded the time limit and was stopped",
                    error_type="render_timeout",
                    details={"timeout_seconds": outcome.get("timeout_s"), "suggestion": "Simplify loops and nested expressions in the template"}), 422)
            if outcome.get("kind") in ("crash", "bad_job"):
                return create_error_response(TemplateProcessingError(
                    message="Template processing failed in the isolated worker",
                    error_type="render_worker_failed",
                    details={"signal": outcome.get("signal"), "suggestion": "The template may exceed memory limits"}), 422)
            err = outcome["error"]
            return create_error_response(DocumentProcessingError(err["message"], err["error_type"], err.get("details")), outcome.get("status", 400))

        # Stage 5: PDF Conversion with Gotenberg
        try:
            gotenberg_url = get_env('GOTENBERG_API_URL')
            if not gotenberg_url:
                raise PDFConversionError(
                    message="Gotenberg service URL not configured",
                    error_type="gotenberg_not_configured",
                    details={"env_var": "GOTENBERG_API_URL"}
                )

            resource_url = f'{gotenberg_url}/forms/libreoffice/convert'

            logger.info(f"Converting to PDF via Gotenberg: {resource_url}")

            with open(file_path, 'rb') as doc_file:
                files = {'files': (
                    file.filename, doc_file, 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')}

                # Make request to Gotenberg with timeout
                response = requests.post(
                    url=resource_url,
                    files=files,
                    timeout=60  # 60 second timeout
                )

            # Check Gotenberg response
            if response.status_code != 200:
                error_details = {
                    "gotenberg_url": resource_url,
                    "status_code": response.status_code,
                    "response_headers": dict(response.headers)
                }

                # Try to extract error message from response
                try:
                    if response.headers.get('content-type', '').startswith('application/json'):
                        error_data = response.json()
                        error_details["error_data"] = error_data
                    else:
                        # First 500 chars
                        error_details["response_text"] = response.text[:500]
                except:
                    error_details["response_text"] = response.text[:
                                                                   500] if response.text else "No response text"

                if response.status_code == 400:
                    message = "Gotenberg rejected the document (bad request)"
                elif response.status_code == 422:
                    message = "Gotenberg could not process the document (unprocessable entity)"
                elif response.status_code == 500:
                    message = "Gotenberg internal server error"
                else:
                    message = f"Gotenberg conversion failed with status {response.status_code}"

                error = PDFConversionError(
                    message=message,
                    error_type="gotenberg_conversion_failed",
                    details=error_details
                )
                return create_error_response(error, 500)

            # Validate response content
            if not response.content:
                error = PDFConversionError(
                    message="Gotenberg returned empty response",
                    error_type="empty_pdf_response",
                    details={"gotenberg_url": resource_url}
                )
                return create_error_response(error, 500)

            # Check if response is actually a PDF
            if not response.content.startswith(b'%PDF'):
                error = PDFConversionError(
                    message="Gotenberg response is not a valid PDF",
                    error_type="invalid_pdf_response",
                    details={
                        "gotenberg_url": resource_url,
                        "content_type": response.headers.get('content-type'),
                        "content_start": response.content[:100].decode('utf-8', errors='ignore')
                    }
                )
                return create_error_response(error, 500)

            logger.info(
                f"PDF conversion successful, size: {len(response.content)} bytes")

        except requests.exceptions.Timeout:
            error = PDFConversionError(
                message="Gotenberg request timed out (60s)",
                error_type="gotenberg_timeout",
                details={
                    "timeout_seconds": 60,
                    "suggestion": "Try with a smaller document or check Gotenberg service health"
                }
            )
            return create_error_response(error, 500)

        except requests.exceptions.ConnectionError as e:
            error = PDFConversionError(
                message=f"Cannot connect to Gotenberg service: {str(e)}",
                error_type="gotenberg_connection_error",
                details={
                    "gotenberg_url": gotenberg_url,
                    "connection_error": str(e),
                    "suggestion": "Check if Gotenberg service is running and accessible"
                }
            )
            return create_error_response(error, 500)

        except Exception as e:
            error = PDFConversionError(
                message=f"PDF conversion error: {str(e)}",
                error_type="pdf_conversion_error",
                details={
                    "gotenberg_url": gotenberg_url,
                    "error": str(e),
                    "error_class": type(e).__name__
                }
            )
            return create_error_response(error, 500)

        # Stage 6: Save PDF Response
        try:
            async with aiofiles.open(pdf_file_path, 'wb') as out_file:
                await out_file.write(response.content)

            logger.info(f"PDF saved successfully: {pdf_file_path}")

        except IOError as e:
            error = FileProcessingError(
                message=f"Failed to save PDF file: {str(e)}",
                error_type="pdf_save_error",
                details={
                    "pdf_path": pdf_file_path,
                    "io_error": str(e)
                }
            )
            return create_error_response(error, 500)

        # Success: Return PDF file; the scratch directory is removed once the response has been sent
        keep_dir = True
        return FileResponse(
            pdf_file_path,
            media_type='application/pdf',
            filename=f"{base_name}.pdf",
            background=BackgroundTask(remove_dir, work_dir)
        )

    except DocumentProcessingError as e:
        # Re-raise our custom errors to be handled by the error response
        logger.error(f"Document processing error: {e.message} - {e.details}")
        return create_error_response(e, 500)

    except Exception as e:
        # Unexpected error - log full traceback and return generic error
        logger.error(f"Unexpected error processing document: {str(e)}")
        logger.error(traceback.format_exc())

        error = DocumentProcessingError(
            message=f"An unexpected error occurred: {str(e)}",
            error_type="unexpected_error",
            details={
                "error": str(e),
                "error_class": type(e).__name__
            }
        )
        return create_error_response(error, 500)

    finally:
        if work_dir and not keep_dir:
            remove_dir(work_dir)
        # Clean up temporary files (except the final PDF which FastAPI will handle)
        cleanup_files = []
        if file_path and file_path != pdf_file_path:
            cleanup_files.append(file_path)

        # Clean up temporary image files if they exist
        if 'processed_images' in locals():
            for image_obj in processed_images.values():
                if hasattr(image_obj, '_temp_file_path'):
                    temp_image_path = image_obj._temp_file_path
                    if temp_image_path and os.path.exists(temp_image_path):
                        cleanup_files.append(temp_image_path)

        for cleanup_file in cleanup_files:
            try:
                if cleanup_file and os.path.exists(cleanup_file):
                    os.remove(cleanup_file)
                    logger.debug(f"Cleaned up temporary file: {cleanup_file}")
            except Exception as e:
                logger.warning(f"Failed to clean up file {cleanup_file}: {e}")
