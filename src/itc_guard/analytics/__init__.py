"""Analytics over a finished reconciliation.

Nothing here recomputes a rupee figure. It joins what the matcher found to
what the statutory module knows, so a supplier can be looked at whole.
"""

from .suppliers import SupplierProfile, build_profiles

__all__ = ["SupplierProfile", "build_profiles"]
