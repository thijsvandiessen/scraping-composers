"""What every Wikidata source shares: the site, its manners and the query service."""

from __future__ import annotations

from composer_http import SourceSession
from composer_schema import EntityDocument, WorkMentionDocument

from .. import HttpSourceAdapter, RefreshCadence
from .parse import BASE_URL
from .query import REQUEST_DELAY_S, TIMEOUT_S


class WikidataSource[Doc: EntityDocument | WorkMentionDocument](HttpSourceAdapter[Doc]):
    """A source read from the Wikidata Query Service, at the endpoint
    ``FetchOptions.wikidata_sparql_url`` names."""

    base_url = BASE_URL
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S
    timeout_s = TIMEOUT_S

    def open_session(self) -> SourceSession:
        session = super().open_session()
        session.api_url = self.options.wikidata_sparql_url
        return session
