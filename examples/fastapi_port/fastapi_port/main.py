"""The Pantry application: the imported routes, the FastAPI profile and the shelf.

Importing this module opens nothing; the shelf is created when a worker starts.
"""

from hinoki import Hinoki
from hinoki.porting import fastapi

from .shelf import ShelfModule

app = Hinoki(title="Pantry", profile=fastapi.PROFILE, modules=[ShelfModule()])
