# Fictional Indian Kanoon-shaped pages (SIM-238)

Hand-written, fictional HTML in the shape of Indian Kanoon pages, used by
`tests/test_draft_citation_check.py`. No real judgment, party or citation:
every year is after 2030 and every name is invented. The tests never make a
network call; these files are fed to fakes.

- `search_results.html` — a search results page with two `result_title` rows.
- `search_empty.html` — a search results page that answered with no row.
- `judgment_equivalent_citations.html` — a judgment page whose "Equivalent
  citations" header prints an AIR citation as `year AIR page` (no court) and
  an SCC citation in the usual order: the alternate rendering the draft check
  must still match.
