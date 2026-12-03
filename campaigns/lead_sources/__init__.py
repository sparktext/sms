"""Connected CRMs that continuous campaigns pull new leads from.

PROVIDERS lists what the "New continuous campaign" screen offers. Only providers with a client are connectable;
the others show as "coming soon".
"""
from .errors import LeadSourceAuthError, LeadSourceError  # noqa: F401

PROVIDERS = [
    {
        "id": "ricochet",
        "name": "Ricochet360",
        "monogram": "R",
        "color": "#e4572e",
        "blurb": "Dialer & lead CRM for insurance and mortgage teams",
        "available": True,
        "url_placeholder": "https://yourcompany.ricochet.me",
        "url_help": "The address you log in to Ricochet with.",
    },
    {"id": "hubspot", "name": "HubSpot", "monogram": "H", "color": "#ff7a59",
     "blurb": "CRM & marketing platform", "available": False},
    {"id": "salesforce", "name": "Salesforce", "monogram": "S", "color": "#00a1e0",
     "blurb": "Enterprise CRM", "available": False},
    {"id": "gohighlevel", "name": "GoHighLevel", "monogram": "G", "color": "#188bf6",
     "blurb": "Agency CRM & funnels", "available": False},
    {"id": "agencyzoom", "name": "AgencyZoom", "monogram": "A", "color": "#2d6cdf",
     "blurb": "Insurance agency sales CRM", "available": False},
    {"id": "zoho", "name": "Zoho CRM", "monogram": "Z", "color": "#e42527",
     "blurb": "Sales CRM", "available": False},
]


def get_client(source):
    """The API client for a connected LeadSource."""
    if source.provider == "ricochet":
        from .ricochet import RicochetClient
        return RicochetClient(source.base_url, source.get_api_key())
    raise LeadSourceError(f"{source.provider} isn't supported yet.")
