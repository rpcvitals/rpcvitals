"""Zero-dependency read-only Python client for RPCVitals public APIs."""

from .client import DEFAULT_BASE_URL, RPCVitalsClient, RPCVitalsError, canonical_compare_slug, slugify

__all__ = ["DEFAULT_BASE_URL", "RPCVitalsClient", "RPCVitalsError", "canonical_compare_slug", "slugify"]
__version__ = "0.1.0"
