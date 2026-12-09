"""Print the LinkedIn person URN for the configured access token.

Uses the official OpenID Connect userinfo endpoint (scopes: openid, profile).
Set the printed value as LINKEDIN_AUTHOR_URN in your .env file.
"""
import os
import sys

import requests
from dotenv import load_dotenv

from publisher.linkedin import USER_AGENT, USERINFO_URL

load_dotenv()
token = os.getenv("LINKEDIN_ACCESS_TOKEN")
if not token:
    sys.exit("LINKEDIN_ACCESS_TOKEN is not set (see .env.example).")

try:
    r = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        timeout=10,
    )
except requests.RequestException as exc:
    sys.exit(f"Could not reach LinkedIn: {type(exc).__name__}")

if r.status_code == 200:
    print(f"urn:li:person:{r.json().get('sub')}")
elif r.status_code in (401, 403):
    sys.exit(f"LinkedIn rejected the token ({r.status_code}). It may be expired or missing "
             "the openid/profile scopes.")
else:
    sys.exit(f"LinkedIn API error {r.status_code}")
