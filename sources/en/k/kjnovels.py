from __future__ import annotations

from collections.abc import Iterable
import json
import logging
from typing import Any
from urllib.parse import quote_plus, unquote, urlparse

from lncrawl.context import ctx
from lncrawl.core import Chapter, Novel, PageSoup, SoupTemplate, Volume
from lncrawl.exceptions import LNException

logger = logging.getLogger(__name__)

FLIGHT_PREFIX = "self.__next_f.push("
CHAPTERS_KEY = '"allChapters":'


class KJNovelsCrawler(SoupTemplate):
    base_url = ["https://kjnovels.com/"]

    can_search = True

    search_item_list_selector = 'div.group:has(> a[href^="/novel/"])'
    search_item_url_selector = 'a[href^="/novel/"]'

    novel_title_selector = "h1"
    novel_tags_selector = 'a[href^="/browse?genre="]'
    novel_synopsis_selector = ".prose"

    chapter_body_selector = "article > div"
    locked_selector = 'main a[href^="/login?callbackUrl="]'

    def build_search_url(self, query: str) -> str:
        return f"{self.scraper.origin}search?q={quote_plus(query)}"

    def parse_search_item_title(self, soup: PageSoup) -> str:
        return soup.select_one("img").get("alt")  # the heading is often streamed outside the card

    def parse_search_item_info(self, soup: PageSoup) -> str:
        return soup.select_one("p").text  # the author, which some cards leave out

    def select_chapter_tags(
        self, tag: PageSoup, novel: Novel, volume: Volume | None = None
    ) -> Iterable[dict[str, Any]]:
        # The novel page lists only the newest chapters and robots.txt disallows the API behind
        # its "show all" button, but every chapter page embeds the complete list.
        self._novel_path = urlparse(novel.url).path.rstrip("/")
        link = tag.select_one(f'a[href^="{self._novel_path}/"]')
        if not link:
            raise LNException("No chapter link on the novel page")

        soup = self.scraper.get_soup(self.absolute_url(link.get("href")))
        scripts = (script.get_text().strip() for script in soup.select("script"))
        # One JSON value may be split over several pushes, so join them before parsing.
        payload = "".join(
            row[1]
            for row in (
                json.loads(text[len(FLIGHT_PREFIX) :].rstrip(";")[:-1])
                for text in scripts
                if text.startswith(FLIGHT_PREFIX)
            )
            if row[0] == 1
        )
        _, found, rest = payload.partition(CHAPTERS_KEY)
        if not found:
            raise LNException("No chapter list on the chapter page")
        chapters: list[dict[str, Any]] = json.JSONDecoder().raw_decode(rest)[0]

        saved = ctx.novels.find_by_url(novel.url)
        rows = ctx.chapters.list(novel_id=saved.id) if saved else []
        stored = {row.serial: row for row in rows if row.is_done}

        # Stored text is matched by id, so after a renumbering it would get the title of another
        # chapter. Stop before anything is saved: only the owner can decide to download it again.
        listed = {unquote(row["slug"]): self._chapter_id(row) for row in chapters}
        for serial, chapter in stored.items():
            slug = unquote(urlparse(chapter.url).path.rstrip("/").rsplit("/", 1)[-1])
            if listed.get(slug, serial) != serial:
                raise LNException(
                    f"{novel.title} was renumbered: {slug} is stored as chapter {serial / 100:g}"
                    f" and is now chapter {listed[slug] / 100:g}"
                )

        # Early-access chapters are for patrons, and only their own page says so: the lists
        # call them unlocked. Leave them out, from the newest back to a free chapter. A free
        # notice (5.1) does not end the search, because locked chapters can come before it.
        for row in reversed(list(chapters)):
            # What is left out is also deleted from the library, so keep what is stored.
            if self._chapter_id(row) not in stored:
                page = self.scraper.get_soup(self._chapter_url(row))
                if not page.select_one(self.chapter_body_selector):
                    if not page.select_one(self.locked_selector):
                        raise LNException(f"Neither text nor a lock on {row['slug']}")
                    logger.info(f"Left out, for patrons only: {row['slug']}")
                    chapters.remove(row)
                    continue
            if row["number"] % 1 == 0:
                break
        if not chapters:
            raise LNException("Every chapter is for patrons only")
        return chapters

    def _chapter_id(self, row: dict[str, Any]) -> int:
        return round(row["number"] * 100)

    def _chapter_url(self, row: dict[str, Any]) -> str:
        return self.absolute_url(f"{self._novel_path}/{row['slug']}")

    def parse_chapter_item(self, soup: dict[str, Any], chapter_id: int) -> Chapter:
        title = soup["title"].strip()
        label = f"Chapter {soup['number']}"
        return Chapter(
            id=self._chapter_id(soup),
            title=label if title in ("", label) else f"{label}: {title}",
            url=self._chapter_url(soup),
        )

    def format_novel(self, novel: Novel) -> None:
        # Stored text is matched by id. The default ids are list positions, so a notice added or
        # removed between chapters (232.1) would leave every later title on the wrong text.
        ids = sorted(chapter.id for chapter in novel.chapters)
        if len(set(ids)) != len(ids):
            raise LNException("Two chapters have the same number")
        super().format_novel(novel)
        for chapter, stable_id in zip(novel.chapters, ids):  # noqa: B905 (strict needs Python 3.10)
            chapter.id = stable_id

    def parse_chapter_body(self, soup: PageSoup, chapter: Chapter) -> None:
        for promo in soup.select('p:-soup-contains("Join our Discord server")'):
            divider = promo.tag.find_previous_sibling()
            if divider and divider.get_text(strip=True) == "~~~":
                divider.extract()
            promo.tag.extract()
        super().parse_chapter_body(soup, chapter)
        if not chapter.body:
            # An empty body is given up on after three tries, an error is tried again every day.
            raise LNException("No chapter text on the page, it may be for patrons only")
