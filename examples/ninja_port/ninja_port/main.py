"""The Library application: the imported routes, the django-ninja profile and the data.

Importing this module opens nothing; the library is created when a worker starts.
"""

from hinoki import Hinoki
from hinoki.porting import django_ninja as ninja

from .library import LibraryModule

app = Hinoki(title="Library", profile=ninja.PROFILE, modules=[LibraryModule()])
