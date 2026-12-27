"""Common short names people type, mapped to the wording each dataset actually uses.

Three datasets store names their own way, and none of them stores the way people speak:

  * the roster writes 「國立成功大學醫學院附設醫院」, so a search for 「成大」 matched nothing;
  * a licence's maker column is English, so 「亞培」 found no maker although 1,373 product names
    contain it;
  * a licence names the virus 「新型冠狀病毒」 or 「SARS-CoV-2」, never 「新冠」.

Only the search term is replaced. The answer still shows the dataset's own wording, and the stored
rows are untouched, so these tables are not part of any curated build's fingerprint: they change
what a question finds, never what an answer says.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from functools import lru_cache
from importlib.resources import files
from typing import Any, NamedTuple

from ..util import tfda_search_normalize

LAB_ALIAS_RULE = "cdc_lab_alias"
LAB_ALIAS_RULE_VERSION = "cdc-lab-alias-v1"
DEVICE_ALIAS_RULE = "tfda_term_alias"
DEVICE_ALIAS_RULE_VERSION = "tfda-term-alias-v3"
# The one search that reads the licence's maker column; everything else reads names.
MANUFACTURER_FIELDS = ("manufacturer",)


class AliasRulesError(Exception):
    """The packaged rule file is missing or does not say what it must say."""


def _parse_entries(document: Any, version: str, key: str) -> dict[str, str]:
    """Return alias -> query, or raise. A half-read table would silently match nothing."""

    try:
        entries = document["entries" if key == "entries" else key]
        aliases = {entry["alias"]: entry["query"] for entry in entries}
    except (KeyError, TypeError) as exc:
        raise AliasRulesError(f"{version}: {key} is missing or malformed") from exc
    if document.get("rule_version") != version:
        raise AliasRulesError(f"{version}: rule_version does not match")
    if not entries or len(aliases) != len(entries):
        raise AliasRulesError(f"{version}: {key} is empty or lists an alias twice")
    for alias, query in aliases.items():
        if not alias or not query or alias == query:
            raise AliasRulesError(f"{version}: {alias!r} -> {query!r} cannot change a search")
        if alias != tfda_search_normalize(alias) or query != tfda_search_normalize(query):
            raise AliasRulesError(f"{version}: {alias!r} -> {query!r} is not normalized text")
    return aliases


def _parse_multi_entries(document: Any, version: str, key: str) -> dict[str, tuple[str, ...]]:
    """Return alias -> ordered query variants; every variant must be normalized and unique."""

    try:
        entries = document[key]
        aliases = {entry["alias"]: entry["queries"] for entry in entries}
    except (KeyError, TypeError) as exc:
        raise AliasRulesError(f"{version}: {key} is missing or malformed") from exc
    if document.get("rule_version") != version:
        raise AliasRulesError(f"{version}: rule_version does not match")
    if not entries or len(aliases) != len(entries):
        raise AliasRulesError(f"{version}: {key} is empty or lists an alias twice")
    parsed: dict[str, tuple[str, ...]] = {}
    for alias, queries in aliases.items():
        if (
            not isinstance(queries, list)
            or not queries
            or not all(isinstance(query, str) for query in queries)
        ):
            raise AliasRulesError(f"{version}: {alias!r} queries must be a non-empty string list")
        variants = tuple(queries)
        if len(set(variants)) != len(variants):
            raise AliasRulesError(f"{version}: {alias!r} lists one query twice")
        if not alias or alias in variants:
            raise AliasRulesError(f"{version}: {alias!r} cannot change a search")
        if alias != tfda_search_normalize(alias) or any(
            query != tfda_search_normalize(query) for query in variants
        ):
            raise AliasRulesError(f"{version}: {alias!r} queries are not normalized text")
        parsed[alias] = variants
    return parsed


_RELATED_FOLD = re.compile(r"[\s\-_\u2010-\u2015]+")


def related_key(text: str) -> str:
    """Fold spacing and hyphens, so 「足部 掃描器」 and 「foot-scanner」 read as the listed term."""

    return _RELATED_FOLD.sub("", tfda_search_normalize(text))


class RelatedTerms(NamedTuple):
    """Registered words near a term no licence uses, and how those devices differ from it."""

    suggest: tuple[str, ...]
    difference: str


def _parse_related_entries(
    document: Any, version: str, product_aliases: Collection[str] = ()
) -> dict[str, RelatedTerms]:
    """Return folded term -> nearby registered words; a term belongs to one entry only.

    A term that is also a product alias is refused: the alias would answer with the nearby
    licences, which is the wrong product, and the note would never be reached.
    """

    if not isinstance(document, dict) or document.get("rule_version") != version:
        raise AliasRulesError(f"{version}: rule_version does not match")
    entries = document.get("related_entries")
    if not isinstance(entries, list) or not entries:
        raise AliasRulesError(f"{version}: related_entries is missing or empty")
    aliases = {related_key(alias) for alias in product_aliases}
    parsed: dict[str, RelatedTerms] = {}
    for entry in entries:
        try:
            terms, suggest = entry["terms"], entry["suggest"]
            difference = entry["difference"]
        except (KeyError, TypeError) as exc:
            raise AliasRulesError(f"{version}: a related entry is malformed") from exc
        for words in (terms, suggest):
            if (
                not isinstance(words, list)
                or not words
                or any(
                    not isinstance(word, str) or not word or word != tfda_search_normalize(word)
                    for word in words
                )
            ):
                raise AliasRulesError(f"{version}: related words must be normalized text")
        if not isinstance(difference, str) or not difference.strip():
            raise AliasRulesError(f"{version}: a related entry must say how the devices differ")
        if len(set(suggest)) != len(suggest):
            raise AliasRulesError(f"{version}: a related entry repeats a suggested word")
        for term in terms:
            key = related_key(term)
            if key in parsed or term in suggest:
                raise AliasRulesError(f"{version}: {term!r} is listed twice")
            if key in aliases:
                raise AliasRulesError(f"{version}: {term!r} is also a product alias")
            parsed[key] = RelatedTerms(tuple(suggest), difference)
    return parsed


def _document(rule: str, version: str) -> Any:
    filename = f"v{version.rsplit('-v', 1)[1]}.json"
    resource = files("taiwan_lab_mcp").joinpath("rules", rule, filename)
    try:
        return json.loads(resource.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AliasRulesError(f"{rule}: rule file cannot be read") from exc


@lru_cache(maxsize=1)
def load_lab_aliases() -> dict[str, str]:
    """Short hospital names the roster's own text does not contain."""

    return _parse_entries(
        _document(LAB_ALIAS_RULE, LAB_ALIAS_RULE_VERSION), LAB_ALIAS_RULE_VERSION, "entries"
    )


@lru_cache(maxsize=1)
def load_device_aliases() -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    """Maker names and product words, kept apart because they read different columns."""

    document = _document(DEVICE_ALIAS_RULE, DEVICE_ALIAS_RULE_VERSION)
    makers = _parse_entries(document, DEVICE_ALIAS_RULE_VERSION, "manufacturer_entries")
    products = _parse_multi_entries(document, DEVICE_ALIAS_RULE_VERSION, "product_entries")
    # Read here too, so a broken related table stops every search and not only the empty ones.
    _parse_related_entries(document, DEVICE_ALIAS_RULE_VERSION, products)
    return makers, products


@lru_cache(maxsize=1)
def load_related_device_terms() -> dict[str, RelatedTerms]:
    """Words people use for devices no licence is named after.

    They are not aliases: the nearby licences are a different kind of device, so returning them
    as the answer would be wrong. The caller mentions them next to an empty answer instead.
    """

    return _parse_related_entries(
        _document(DEVICE_ALIAS_RULE, DEVICE_ALIAS_RULE_VERSION),
        DEVICE_ALIAS_RULE_VERSION,
        load_device_aliases()[1],
    )


def related_device_terms(query: str) -> RelatedTerms | None:
    """The nearby registered words for a query, however it was spaced or hyphenated."""

    return load_related_device_terms().get(related_key(query))


def apply_lab_aliases(words: list[str]) -> list[str]:
    """Replace each word on its own, so 「成大 傷寒」 becomes 「成功大學 傷寒」."""

    aliases = load_lab_aliases()
    return [aliases.get(word, word) for word in words]


def apply_device_alias(query: str, *, fields: tuple[str, ...]) -> str:
    """Compatibility helper returning the first resolved query variant."""

    return apply_device_aliases(query, fields=fields)[0]


def apply_device_aliases(query: str, *, fields: tuple[str, ...]) -> tuple[str, ...]:
    """Expand one spoken term into every source wording, keeping deterministic priority."""

    makers, products = load_device_aliases()
    if tuple(fields) == MANUFACTURER_FIELDS:
        return (makers.get(query, query),)
    return products.get(query, (query,))
