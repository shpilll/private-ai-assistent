import os
from urllib.request import Request, urlopen


def owner_headers():
    return {"Authorization": f"Bearer {os.environ['LIFEOS_OWNER_TOKEN']}"}


def owner_urlopen(request, timeout=5):
    if isinstance(request, str):
        request = Request(request)
    request.add_unredirected_header("Authorization", owner_headers()["Authorization"])
    return urlopen(request, timeout=timeout)
