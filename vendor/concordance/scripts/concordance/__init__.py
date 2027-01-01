"""Concordance — a self-hosted evidence-and-claim ledger.

Wave A ships the core module only::

    from concordance.ledger import Ledger, LedgerError
"""
from concordance.ledger import Ledger, LedgerError

__all__ = ["Ledger", "LedgerError"]
__version__ = "0.1.0"
