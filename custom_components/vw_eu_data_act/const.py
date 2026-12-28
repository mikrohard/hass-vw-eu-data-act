"""Constants for the VW EU Data Act integration."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

DOMAIN = "vw_eu_data_act"


def raw_unique_id(vin: str, key: str) -> str:
    """Unique_id for a raw data-point sensor.

    Dataset ``key`` UUIDs are shared across vehicles, so they must be namespaced
    by VIN to avoid collisions between config entries (one entry's entity would
    otherwise be dropped by the registry).
    """
    return f"{vin}_{key}"

# --- Portal / OIDC endpoints ---------------------------------------------
# The portal moved from eu-data-act.drivesomethinggreater.com; the old host
# now answers every request with a 301 to the new one.
BASE_URL = "https://eu-data-act.vwgroup-datahub.com"
LEGACY_BASE_URL = "https://eu-data-act.drivesomethinggreater.com"
# Identity provider hosts a login may be sent to. Since "identity kit 2.0"
# (December 2026) most brands sign in on group.identity.vwgroup.io.
IDENTITY_HOSTS = frozenset({"identity.vwgroup.io", "group.identity.vwgroup.io"})

CALLBACK_LOGIN_PATH = "/services/callbacklogin"

# The portal only accepts logins it started itself: this servlet sets a
# login_nonce cookie and hands out the authorize URL carrying the same nonce.
# It answers HTTP 500 without a portal page as Referer, which also determines
# the country/language of the flow.
LOGIN_START_PATH = "/services/redirect/authentication"
LOGIN_PAGE_PATH = "/de/en/login.html"

# --- Multi-brand configuration --------------------------------------------
# "state" is the brand value the portal expects; it picks the OIDC client itself.

BRANDS: dict[str, dict[str, str]] = {
    "volkswagen": {
        "display_name": "Volkswagen",
        "state": "VOLKSWAGEN_PASSENGER_CARS",
    },
    "audi": {
        "display_name": "Audi",
        "state": "AUDI",
    },
    "skoda": {
        "display_name": "Škoda",
        "state": "SKODA",
    },
    "seat": {
        "display_name": "SEAT",
        "state": "SEAT",
    },
    "cupra": {
        "display_name": "CUPRA",
        "state": "CUPRA",
    },
}

BRAND_CHOICES: dict[str, str] = {k: v["display_name"] for k, v in BRANDS.items()}

# Default brand for backward compatibility with existing config entries
DEFAULT_BRAND = "volkswagen"

# Config entry key for brand selection
CONF_BRAND = "brand"


def get_portal_brand(brand: str = DEFAULT_BRAND) -> str:
    """Return the portal's identifier for the given brand."""
    return BRANDS.get(brand, BRANDS[DEFAULT_BRAND])["state"]


# proxy_api paths (relative to BASE_URL)
VEHICLES_PATH = "/proxy_api/consent/me/vehicles"
RELATION_PATH = "/proxy_api/vum/v2/users/me/relations/{vin}"
METADATA_PATH = "/proxy_api/euda-apim/datarequest/vehicles/{vin}/metadata/partial"
LIST_PATH = "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/list"
DOWNLOAD_PATH = "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/download"

def _integration_version() -> str:
    """Read the canonical integration version from the HA manifest."""
    try:
        manifest = json.loads(Path(__file__).with_name("manifest.json").read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return "unknown"
    if not isinstance(manifest, dict):
        return "unknown"
    return manifest.get("version", "unknown")

USER_AGENT = f"{DOMAIN}/{_integration_version()}"

# --- Config entry keys ----------------------------------------------------
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_VIN = "vin"
CONF_IDENTIFIER = "identifier"
CONF_NICKNAME = "nickname"

# --- Scheduling -----------------------------------------------------------
# Datasets land ~every 15 min; refresh shortly after the next expected drop.
DATASET_INTERVAL = timedelta(minutes=15)
POST_DATASET_BUFFER = timedelta(seconds=45)
RETRY_INTERVAL = timedelta(minutes=1)
MIN_INTERVAL = timedelta(seconds=30)

# Files with this suffix carry no payload and are skipped.
NO_CONTENT_SUFFIX = "_no_content_found.zip"
