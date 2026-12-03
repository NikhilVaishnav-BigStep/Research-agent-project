"""User interface: the web frontend (HTML, CSS and vanilla JavaScript).

    index.html        the page shell (sidebar + page area)
    css/              base (tokens, type), layout, components, pages
    js/app.js         hash router; js/pages/ holds one module per page
    js/api.js         calls to the API (same origin)

Served by the API under /app/ (api/web.py): start `uv run uvicorn api.main:app` and open
http://127.0.0.1:8000. There is no build step and no dependency.
"""
