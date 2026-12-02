"""``hinoki parity``: run one request catalogue against two servers and compare.

catalogue = Catalogue.load("parity.toml")
async with Runner(ref=REF, cand=CAND, catalogue=catalogue) as runner:
    result = await runner.arun_case(catalogue.cases[0])
assert result.ok, result.explain()
"""

from hinoki.parity.catalogue import Case, Catalogue, CatalogueError, Divergence
from hinoki.parity.compare import Difference
from hinoki.parity.report import Report, Result
from hinoki.parity.runner import Runner

__all__ = [
    "Case",
    "Catalogue",
    "CatalogueError",
    "Difference",
    "Divergence",
    "Report",
    "Result",
    "Runner",
]
