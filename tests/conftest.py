import warnings

# Third-party transitive warning from fastapi/starlette testclient on this env.
# Must be set before importing fastapi.testclient.
warnings.filterwarnings("ignore", message=r".*httpx2.*", category=DeprecationWarning)
warnings.filterwarnings("ignore", message=r".*httpx.*starlette\.testclient.*deprecated.*", category=DeprecationWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"starlette\.testclient")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"fastapi\.testclient")

from fastapi.testclient import TestClient  # noqa: E402,F401
