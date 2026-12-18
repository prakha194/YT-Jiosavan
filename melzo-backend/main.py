"""Server entry point.

Replace this file with your server: routes, fetching and download endpoints.
Listen on the port the host gives you, or Docker and Render cannot reach it:

    import os
    port = int(os.environ.get("PORT", "8000"))
"""

import os

PORT = int(os.environ.get("PORT", "8000"))

if __name__ == "__main__":
    raise SystemExit(
        "main.py is a placeholder. Put your server here; it should listen on PORT=%d." % PORT
    )
