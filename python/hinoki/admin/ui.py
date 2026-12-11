"""The admin's assets moved to ``hinoki/ui/assets``; this name still finds them.

``hinoki.admin.ui.__path__`` is that directory, as it was when the assets lived
here, so code that located them through this package keeps working.
"""

from hinoki.ui.templates import ASSETS

__path__ = [str(ASSETS)]
