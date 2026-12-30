from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "sqlite:///composers.db"
    # Postgres only: the schema holding silver. rebuild-silver builds into a
    # staging schema and renames it into this name, so nothing else may live
    # here — it is replaced wholesale by every rebuild.
    silver_schema: str = "silver"
    # Where promote writes gold and the gold API reads it: a SQLite file, or a
    # Postgres server of its own (see docker-compose's postgres-gold).
    gold_database_url: str = "sqlite:///gold.db"
    # Postgres only: the schema holding gold, replaced wholesale by every promote
    # just as silver_schema is by every rebuild.
    gold_schema: str = "gold"
    gold_min_referrers: int = 1
    # The Neo4j server export-neo4j loads gold into (see docker-compose's neo4j).
    neo4j_url: str = "bolt://localhost:7688"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("composers")
    bucket_path: str = "./raw-data"
    scraper_contact_email: str | None = None

    admin_api_key: SecretStr | None = None

    # Log level for the CLI and the admin API. Fetches narrate themselves at
    # INFO; DEBUG adds a line per request.
    log_level: str = "INFO"

    # Pages already fetched by a scraper, so a source whose archive never changes
    # is fetched once. Deleting the file is the hard reset; PAGE_CACHE_ENABLED=false
    # bypasses it for a run (see composer_http.pages).
    page_cache_path: str = "./page-cache.db"
    page_cache_enabled: bool = True

    # The names the wikidata_performers source looks up, one per line. Written
    # from silver by `composer-ingest performer-names`.
    performer_names_path: str = "./performer-names.txt"

    # The endpoint the Wikidata sources query; unset is the one they were written
    # for (composer_scrapers.wikidata.query.SPARQL_URL). See #520 before changing it.
    wikidata_sparql_url: str | None = None

    # The pipeline history: one NDJSON line per pipeline command, with its
    # timings, appended and never rewritten (see composer_cli.history). Empty
    # switches it off.
    pipeline_log_path: str = "./pipeline-runs.ndjson"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
