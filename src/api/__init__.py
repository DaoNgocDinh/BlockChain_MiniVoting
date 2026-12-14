"""HTTP application, live node runtime, and wire schemas (Owner: TV3).

Keep this package initializer free of eager imports from `src.api.app` or
`src.api.runtime` so `src.consensus` can import `src.api.schemas` without
circular imports.
"""
