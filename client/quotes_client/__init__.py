"""Client for the quotes API. Standard library only."""

from quotes_client.client import QuotesClient
from quotes_client.errors import QuotesError, RateLimitError

__all__ = ["QuotesClient", "QuotesError", "RateLimitError"]
