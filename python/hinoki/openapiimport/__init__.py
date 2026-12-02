"""Generate a Hinoki package from an OpenAPI document (``hinoki import openapi``).

The generator reads JSON only and never imports, evaluates or executes anything
that comes from the document: every name goes through ``hinoki.sourcenames`` and
every string through ``literal``.
"""
