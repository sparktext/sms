class LeadSourceError(Exception):
    """Talking to a CRM failed. `message` is safe to show the user (never contains the API key)."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class LeadSourceAuthError(LeadSourceError):
    """The CRM rejected the API key: stop syncing until someone enters a new one."""

    def __init__(self, message: str = "The CRM rejected the API key. Check the key and connect again."):
        super().__init__(message, retryable=False)
