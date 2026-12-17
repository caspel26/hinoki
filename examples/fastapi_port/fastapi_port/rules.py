"""The promises the port keeps, run by ``hinoki check``.

The old API had public reads by accident of having no dependency; here every
route names its access policy.
"""

from hinoki import rules

policy = rules.RuleSet(rules.Actions.require_access(match="fastapi_port.*"))
