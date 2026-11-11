import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from email_validator import validate_email, EmailNotValidError


def email_address(value):
    if not (value or "").strip():
        raise ValueError("Email address is missing.")
    try:
        address = validate_email(value.strip(), check_deliverability=False, allow_smtputf8=False).normalized
    except EmailNotValidError:
        raise ValueError("Email address has invalid syntax.") from None
    # Deliberate business deduplication policy: case-insensitive, no dot/plus stripping.
    return address, address.casefold()


def text(value, limit=255):
    value = (value or "").strip()
    if len(value) > limit or any(ord(c) < 32 and c not in "\n\t\r" for c in value):
        raise ValueError("Field is too long or contains control characters.")
    return value


def public_url(value):
    value = text(value, 2048)
    if not value:
        return "", ""
    if "://" not in value:
        value = "https://" + value
    try:
        p = urlsplit(value)
        host = (p.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        port = p.port
    except (ValueError, UnicodeError):
        raise ValueError("Invalid URL.") from None
    if p.scheme not in {"http", "https"} or p.username or p.password or port not in {None, 80, 443}:
        raise ValueError("URL must be public HTTP(S), without credentials or custom ports.")
    try:
        ipaddress.ip_address(host)
        raise ValueError("Use a public website hostname, not an IP address.")
    except ValueError as exc:
        if str(exc).startswith("Use a public"):
            raise
    if not re.fullmatch(r"[a-z0-9.-]+", host) or "." not in host or host.endswith((".localhost", ".local", ".internal", ".invalid")):
        raise ValueError("Website hostname is not a public domain.")
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in host.split(".")):
        raise ValueError("Invalid website hostname.")
    domain = host[4:] if host.startswith("www.") else host
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((p.scheme, netloc, p.path or "/", p.query, "")), domain


COUNTRIES = {"US": "US", "USA": "US", "UNITED STATES": "US", "UNITED STATES OF AMERICA": "US",
             "CA": "CA", "CANADA": "CA", "DK": "DK", "DENMARK": "DK", "DANMARK": "DK"}


def normalize_row(row):
    company = text(row.get("company"))
    if not company:
        raise ValueError("Company is required.")
    email, key = email_address(row.get("email", ""))
    website, domain = public_url(row.get("website", ""))
    source, _ = public_url(row.get("source_url", ""))
    country_raw = text(row.get("country"), 80).upper()
    country = COUNTRIES.get(country_raw, country_raw if re.fullmatch(r"[A-Z]{2}", country_raw) else "")
    if country_raw and not country:
        raise ValueError("Use an ISO two-letter country code, USA, Canada, or Denmark.")
    timezone = text(row.get("timezone"), 80)
    if timezone:
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError:
            raise ValueError("Timezone must be an IANA timezone name.") from None
    phone = text(row.get("phone"), 80)
    return dict(email=email, email_key=key, company=company,
                company_key=" ".join(company.casefold().split()),
                contact_name=text(row.get("contact_name")), website=website, domain=domain,
                phone=phone, phone_key=re.sub(r"\D", "", phone), country=country,
                timezone=timezone, industry=text(row.get("industry")), source_url=source,
                notes=text(row.get("notes"), 10000))
