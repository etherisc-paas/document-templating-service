"""Document rendering and linting (no web framework).

This module holds everything the isolated worker needs to fill a Word template or lint it: the Jinja/docxtpl handling, the
error types and the helpers. It deliberately does NOT import FastAPI, requests or aiofiles: the worker is a fresh Python process
for every request, and importing the whole web application (`main`) cost about 2 seconds per document.
`main` re-exports these names, so `main.render_document` etc. keep working.
"""

from typing import Any, Dict, Optional
import base64
import logging
import os
import tempfile
import traceback

from docx.opc.exceptions import PackageNotFoundError
from docx.shared import Mm
from docxtpl import DocxTemplate, InlineImage
from jinja2 import ChainableUndefined, StrictUndefined, TemplateNotFound, TemplateRuntimeError, TemplateSyntaxError, Undefined, UndefinedError
from jinja2.exceptions import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment
from pydantic import BaseModel

from models.schemas import LintOptions
from template_policy import PolicyEnvironment, TemplatePolicyError
from services.docx_linter import DocxJinjaLinterService

logger = logging.getLogger(__name__)

class DictToObject:
    """Convert dictionary to object with dot notation access while preserving dict methods"""

    def __init__(self, dictionary, undefined_class=None):
        # Store original dictionary for dict methods
        self._original_dict = dictionary.copy()

        # Store undefined class for nested objects
        if undefined_class is not None:
            self.__dict__['_undefined_class'] = undefined_class

        for key, value in dictionary.items():
            if isinstance(value, dict):
                value = DictToObject(value, undefined_class)
            elif isinstance(value, list):
                value = [DictToObject(item, undefined_class) if isinstance(
                    item, dict) else item for item in value]
            setattr(self, key, value)

    def items(self):
        """Return items like a dictionary"""
        return self._original_dict.items()

    def keys(self):
        """Return keys like a dictionary"""
        return self._original_dict.keys()

    def values(self):
        """Return values like a dictionary (but converted to objects)"""
        return [getattr(self, key) for key in self._original_dict.keys()]

    def get(self, key, default=None):
        """Get value like a dictionary"""
        return getattr(self, key, default)

    def __getitem__(self, key):
        """Support dict[key] syntax"""
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def __getattr__(self, name):
        """Handle missing attributes gracefully"""
        # Avoid recursion by checking __dict__ directly
        if name == '_undefined_class':
            return SilentUndefined  # Default fallback

        # Return the undefined class instance that was set
        undefined_class = self.__dict__.get(
            '_undefined_class', SilentUndefined)
        return undefined_class(name=name)

    def __contains__(self, key):
        """Support 'key in dict' syntax"""
        return hasattr(self, key)

    def __len__(self):
        """Support len(dict) syntax"""
        return len(self._original_dict)

    def __iter__(self):
        """Support iteration over keys"""
        return iter(self._original_dict.keys())

def build_jinja_env(undefined_class):
    """Jinja environment used to render user-supplied .docx templates.

    MUST be sandboxed: templates are untrusted input. A plain Environment lets a template
    reach os/subprocess via e.g. cycler.__init__.__globals__ and run shell commands as root
    (incident 2026-11-15). The immutable sandbox blocks underscore attributes, unsafe
    callables and mutation of containers. On top of that PolicyEnvironment (template_policy.py)
    refuses every template that uses more than variables, attribute access, loops and simple
    conditions, before anything is rendered, and has no Jinja globals (cycler, range, dict, ...).
    """
    return PolicyEnvironment(undefined=undefined_class)

def convert_dict_to_object(data, undefined_class=None):
    """Recursively convert dictionaries to objects for dot notation access"""
    if isinstance(data, dict):
        return DictToObject(data, undefined_class)
    elif isinstance(data, list):
        return [convert_dict_to_object(item, undefined_class) for item in data]
    else:
        return data

class SilentChainableUndefined(ChainableUndefined):
    """
    ChainableUndefined that renders as empty string (silent mode)
    Perfect for production - missing variables disappear silently
    Handles chained access like missing_object.property gracefully
    """
    __slots__ = ()

    def __str__(self):
        return ''

    def __unicode__(self):
        return u''

class DebugChainableUndefined(ChainableUndefined):
    """
    ChainableUndefined that shows variable names for debugging
    Perfect for development - shows exactly which variables are missing
    Handles chained access and shows full path like [MISSING: obj.prop.chain]
    """
    __slots__ = ()

    def __str__(self):
        """Return the variable name for debugging"""
        if hasattr(self, '_undefined_name') and self._undefined_name:
            return f"[MISSING: {self._undefined_name}]"
        return "[MISSING: unknown]"

    def __unicode__(self):
        return str(self)

    def __getattr__(self, name):
        """Override to track the full path"""
        current_name = getattr(self, '_undefined_name', 'unknown')

        if current_name and current_name != 'unknown':
            full_name = f"{current_name}.{name}"
        else:
            full_name = name

        return self.__class__(name=full_name)

    def __getitem__(self, name):
        """Override for bracket access"""
        current_name = getattr(self, '_undefined_name', 'unknown')

        if current_name and current_name != 'unknown':
            full_name = f"{current_name}[{name}]"
        else:
            full_name = f"[{name}]"

        return self.__class__(name=full_name)

class PropertyMissingChainableUndefined(ChainableUndefined):
    """
    ChainableUndefined that shows a standard "property missing" message
    Good for user-facing templates where you want consistent messaging
    Handles chained access gracefully
    """
    __slots__ = ()

    def __str__(self):
        return '<property missing in json>'

    def __unicode__(self):
        return u'<property missing in json>'

class SilentUndefined(Undefined):
    """
    An undefined that silently ignores missing variables by rendering as empty string.
    This allows templates to be more forgiving of missing data.
    """

    def __str__(self):
        return ''

    def __unicode__(self):
        return u''

    def __bool__(self):
        return False

    def __nonzero__(self):  # Python 2 compatibility
        return False

    def __getattr__(self, name):
        # For nested attributes, preserve the path but still return SilentUndefined
        if self._undefined_name:
            full_name = f"{self._undefined_name}.{name}"
        else:
            full_name = name
        return self.__class__(name=full_name)

    def __getitem__(self, name):
        # For dictionary access, preserve the path but still return SilentUndefined
        if self._undefined_name:
            full_name = f"{self._undefined_name}[{name}]"
        else:
            full_name = f"[{name}]"
        return self.__class__(name=full_name)

class DocumentProcessingError(Exception):
    """Base class for document processing errors"""

    def __init__(self, message: str, error_type: str, details: Dict[str, Any] = None):
        self.message = message
        self.error_type = error_type
        self.details = details or {}
        super().__init__(self.message)

class TemplateProcessingError(DocumentProcessingError):
    """Errors related to template processing"""
    pass

class FileProcessingError(DocumentProcessingError):
    """Errors related to file operations"""
    pass

class ImageData(BaseModel):
    """Model for inline image data"""
    data: str  # Base64 encoded image data
    width_mm: Optional[float] = None  # Width in millimeters
    height_mm: Optional[float] = None  # Height in millimeters
    width_px: Optional[int] = None  # Width in pixels (alternative to mm)
    height_px: Optional[int] = None  # Height in pixels (alternative to mm)

def handle_template_error(e: Exception, file_path: str) -> TemplateProcessingError:
    """Convert Jinja2/docxtpl errors to structured template errors"""
    if isinstance(e, TemplatePolicyError):
        return TemplateProcessingError(
            message=f"Template not accepted: {e}. Templates may only use variables, attribute access, loops and simple conditions.",
            error_type="template_policy_violation",
            details={"file": file_path, "violations": e.violations},
        )
    if isinstance(e, TemplateSyntaxError):
        return TemplateProcessingError(
            message=f"Template syntax error: {str(e)}",
            error_type="template_syntax_error",
            details={
                "file": file_path,
                "line": getattr(e, 'lineno', None),
                "column": getattr(e, 'colno', None),
                "template_name": getattr(e, 'name', None),
                "syntax_error": str(e)
            }
        )
    elif isinstance(e, UndefinedError):
        error_message = str(e)
        suggestion = "Check your template variables match the provided data"

        # Handle specific case of accessing attributes on dict objects
        if "dict object" in error_message and "has no attribute" in error_message:
            # Extract the attribute name from the error message
            parts = error_message.split("has no attribute")
            if len(parts) > 1:
                attr_name = parts[1].strip().strip("'\"")
                suggestion = f"The template is trying to access '.{attr_name}' on a dictionary. Use bracket notation like {{{{data['{attr_name}']}}}} instead of {{{{data.{attr_name}}}}} or ensure your data structure provides objects with attributes rather than dictionaries."

        return TemplateProcessingError(
            message=f"Undefined variable in template: {error_message}",
            error_type="undefined_variable",
            details={
                "file": file_path,
                "undefined_variable": error_message,
                "suggestion": suggestion
            }
        )
    elif isinstance(e, TemplateRuntimeError):
        return TemplateProcessingError(
            message=f"Template runtime error: {str(e)}",
            error_type="template_runtime_error",
            details={
                "file": file_path,
                "runtime_error": str(e)
            }
        )
    elif isinstance(e, TemplateNotFound):
        return TemplateProcessingError(
            message=f"Template not found: {str(e)}",
            error_type="template_not_found",
            details={
                "file": file_path,
                "template_name": str(e)
            }
        )
    elif isinstance(e, TemplateError):
        return TemplateProcessingError(
            message=f"Template error: {str(e)}",
            error_type="template_error",
            details={
                "file": file_path,
                "template_error": str(e)
            }
        )
    elif isinstance(e, PackageNotFoundError):
        return TemplateProcessingError(
            message=f"Document format issue: The template file appears to be corrupted or incompatible. {str(e)}",
            error_type="template_document_corruption",
            details={
                "file": file_path,
                "docx_error": str(e),
                "suggestion": "The template may have been generated incorrectly or corrupted. Try recreating the template with proper Jinja2 syntax in a standard Word document."
            }
        )
    elif isinstance(e, (TypeError, ValueError, ZeroDivisionError, ArithmeticError)):
        return TemplateProcessingError(
            message=f"Template runtime error: {str(e)}",
            error_type="template_runtime_error",
            details={
                "file": file_path,
                "runtime_error": str(e),
                "error_class": type(e).__name__,
                "suggestion": "Check that template variables have the correct data types and values"
            }
        )
    else:
        return TemplateProcessingError(
            message=f"Unknown template processing error: {str(e)}",
            error_type="unknown_template_error",
            details={
                "file": file_path,
                "error": str(e),
                "error_class": type(e).__name__
            }
        )

def process_base64_image(image_data: ImageData, doc: DocxTemplate, image_name: str) -> InlineImage:
    """
    Process base64 image data and create an InlineImage object for docxtpl.

    Args:
        image_data: ImageData object containing base64 data and dimensions
        doc: DocxTemplate instance 
        image_name: Name/identifier for the image

    Returns:
        InlineImage object ready for template rendering

    Raises:
        FileProcessingError: If image processing fails
    """
    try:
        # Decode base64 image data
        image_bytes = base64.b64decode(image_data.data)

        # Create temporary file for the image
        with tempfile.NamedTemporaryFile(delete=False, suffix='.png') as temp_file:
            temp_file.write(image_bytes)
            temp_file_path = temp_file.name

        # Determine dimensions - prioritize mm over px
        width = None
        height = None

        if image_data.width_mm is not None:
            width = Mm(image_data.width_mm)
        elif image_data.width_px is not None:
            # Convert pixels to mm (assuming 96 DPI: 1 inch = 25.4mm, 96px = 25.4mm)
            width = Mm(image_data.width_px * 25.4 / 96)

        if image_data.height_mm is not None:
            height = Mm(image_data.height_mm)
        elif image_data.height_px is not None:
            height = Mm(image_data.height_px * 25.4 / 96)

        # Create InlineImage object
        if width and height:
            inline_image = InlineImage(
                doc, temp_file_path, width=width, height=height)
        elif width:
            inline_image = InlineImage(doc, temp_file_path, width=width)
        elif height:
            inline_image = InlineImage(doc, temp_file_path, height=height)
        else:
            # Use default size if no dimensions specified
            inline_image = InlineImage(doc, temp_file_path)

        # Store temp file path for later cleanup (don't delete immediately)
        inline_image._temp_file_path = temp_file_path

        logger.info(f"Successfully processed image: {image_name}")
        return inline_image

    except Exception as e:
        # Clean up temporary file if it exists
        if 'temp_file_path' in locals() and os.path.exists(temp_file_path):
            os.unlink(temp_file_path)

        raise FileProcessingError(
            message=f"Failed to process image '{image_name}': {str(e)}",
            error_type="image_processing_error",
            details={
                "image_name": image_name,
                "error": str(e),
                "error_class": type(e).__name__,
                "suggestion": "Ensure image data is valid base64 encoded PNG"
            }
        )

def process_images(images_data: Optional[Dict[str, ImageData]], doc: DocxTemplate) -> Dict[str, InlineImage]:
    """
    Process all images in the request and return a dictionary of InlineImage objects.

    Args:
        images_data: Dictionary of image data from the request
        doc: DocxTemplate instance

    Returns:
        Dictionary mapping image names to InlineImage objects
    """
    if not images_data:
        return {}

    processed_images = {}

    for image_name, image_data in images_data.items():
        try:
            processed_images[image_name] = process_base64_image(
                image_data, doc, image_name)
            logger.info(f"Processed image: {image_name}")
        except Exception as e:
            logger.error(f"Failed to process image {image_name}: {str(e)}")
            raise  # Re-raise to be handled by the main error handling

    logger.info(f"Successfully processed {len(processed_images)} images")
    return processed_images

# Initialize linter service
linter_service = DocxJinjaLinterService()

def _error_payload(e: DocumentProcessingError) -> Dict[str, Any]:
    return {"message": e.message, "error_type": e.error_type, "details": e.details}

def render_document(job: Dict[str, Any]) -> Dict[str, Any]:
    """Stages 2-4 of document processing. Runs ONLY inside the isolated worker (see isolation.py)."""
    file_path, filename = job["file_path"], job["filename"]
    template_data, images_data, api_undefined_behavior = job["data"], job.get("images"), job.get("undefined_behavior")

    # Stage 2: template loading and image processing
    try:
        document = DocxTemplate(file_path)
        if images_data:
            processed_images = process_images(images_data, document)
            context_data = template_data.copy()
            context_data.update(processed_images)
        else:
            context_data = template_data
    except Exception as e:
        return {"ok": False, "status": 400, "error": _error_payload(handle_template_error(e, filename))}

    # Stage 3: rendering with configurable undefined behaviour
    try:
        undefined_behavior = (api_undefined_behavior if api_undefined_behavior is not None
                              else os.environ.get("UNDEFINED_BEHAVIOR", "silent")).lower()
        if undefined_behavior == "debug":
            undefined_class = DebugChainableUndefined
        elif undefined_behavior == "silent":
            undefined_class = SilentChainableUndefined
        elif undefined_behavior == "property_missing":
            undefined_class = PropertyMissingChainableUndefined
        else:
            undefined_class = StrictUndefined

        context_data_with_objects = {key: convert_dict_to_object(value, undefined_class) for key, value in context_data.items()}
        jinja_env = build_jinja_env(undefined_class)

        # docxtpl calls jinja2.Template(src_xml) directly, bypassing our environment: patch it for the duration of the render.
        # Safe here because this process renders exactly one document and exits.
        import jinja2
        from jinja2 import Template as OriginalTemplate

        class PatchedTemplate(OriginalTemplate):
            def __new__(cls, source, environment=None, **kwargs):
                return super().__new__(cls)

            def __init__(self, source, environment=None, **kwargs):
                super().__init__(source, environment or jinja_env, **kwargs)

        jinja2.Template = PatchedTemplate
        try:
            import docxtpl.template
            if hasattr(docxtpl.template, 'Template'):
                docxtpl.template.Template = PatchedTemplate
        except Exception:
            pass
        document.render(context_data_with_objects, jinja_env)
    except Exception as e:
        logger.error(f"Template rendering error: {type(e).__name__}: {str(e)}")
        logger.error(f"Template rendering traceback: {traceback.format_exc()}")
        return {"ok": False, "status": 400, "error": _error_payload(handle_template_error(e, filename))}

    # Stage 4: save the rendered document over the upload
    try:
        document.save(file_path)
    except Exception as e:
        return {"ok": False, "status": 500, "error": _error_payload(FileProcessingError(
            message=f"Failed to save rendered document: {str(e)}", error_type="document_save_error", details={"error": str(e)}))}
    return {"ok": True}

async def lint_document_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """Lint a document. Runs ONLY inside the isolated worker."""
    options = LintOptions(**job["options"]) if job.get("options") else None
    result = await linter_service.lint_docx_file(file_content=base64.b64decode(job["content_b64"]), filename=job["filename"], options=options)
    return {"ok": True, "result": result.model_dump(mode="json")}
