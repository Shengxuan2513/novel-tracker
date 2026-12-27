"""
Master Index Probe.
Responsible for lightweight metadata monitoring and catalog probing.
"""

from dataclasses import dataclass
from typing import List

from core.heuristic_catalog import HeuristicCatalogExtractor


@dataclass
class ChapterMetadata:
    index: int
    title: str
    url: str
    chapter_num: float


class MasterProbe:
    """Adapt the shared paginated catalog reader to the legacy download API."""

    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout
        self.catalog = HeuristicCatalogExtractor(timeout=timeout)
        self.headers = self.catalog.headers
        self.metadata = {}

    async def probe_catalog(self, catalog_url: str) -> List[ChapterMetadata]:
        self.metadata, rows = await self.catalog.discover_catalog(catalog_url)
        return [ChapterMetadata(*row) for row in rows]
