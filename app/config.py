import os
from dataclasses import dataclass

from dotenv import load_dotenv
from app.paths import ROOT, database_url
from app.campaigns import normalize_targets


@dataclass(frozen=True)
class Settings:
    database_url: str
    active_countries: frozenset[str]

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env", override=False)
        if os.getenv("SEND_MODE", "dry-run") != "dry-run":
            raise ValueError("This milestone supports SEND_MODE=dry-run only.")
        countries = frozenset(normalize_targets(os.getenv("ACTIVE_COUNTRIES", "US").split(",")))
        return cls(database_url(os.getenv("DATABASE_URL", "sqlite:///data/outreach.db")), countries)
