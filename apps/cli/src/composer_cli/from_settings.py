"""The CLI's databases and fetch options, from the settings.

The packages take what they need as arguments; this is where the command line
and the settings are turned into those arguments.
"""

from pathlib import Path

from composer_build import BuildTarget, build_target
from composer_config import settings
from composer_models.db import get_engine
from composer_scrapers import FetchOptions
from sqlalchemy import Engine


def silver_engine(database_url: str) -> Engine:
    return get_engine(database_url, schema=settings.silver_schema)


def silver_target(database_url: str) -> BuildTarget:
    return build_target(database_url, settings.silver_schema)


def gold_engine(gold_url: str) -> Engine:
    """An engine for reading gold that keeps following it when a promote swaps it."""
    return get_engine(gold_url, schema=settings.gold_schema, follow_swap=True)


def gold_target(gold_url: str) -> BuildTarget:
    return build_target(gold_url, settings.gold_schema)


def fetch_options() -> FetchOptions:
    return FetchOptions(
        contact_email=settings.scraper_contact_email,
        page_cache_path=Path(settings.page_cache_path) if settings.page_cache_enabled else None,
        performer_names_path=Path(settings.performer_names_path),
        wikidata_sparql_url=settings.wikidata_sparql_url,
    )
