"""AWS Lambda (crp-uptime-check), run every 5 minutes: fails if the site doesn't answer.
The crp-site-down alarm emails when it fails twice in a row."""
import os
import urllib.request


def handler(event, context):
    url = os.environ["SITE_URL"]
    with urllib.request.urlopen(url, timeout=15) as resp:
        if resp.status != 200:
            raise RuntimeError(f"{url} answered {resp.status}")
    return {"ok": url}
