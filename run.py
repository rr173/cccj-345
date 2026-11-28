"""Serve the warehouse API.

    uvicorn run:app --reload
    WAREHOUSE_DB=/tmp/demo.db uvicorn run:app
"""

import os

from app.api import create_app

app = create_app(os.environ.get("WAREHOUSE_DB", "warehouse.db"))
