"""Resilience Copilot: a local agentic AI pilot for on-call reliability questions.

Package layout (data flows top to bottom):
    config.py      settings from environment variables
    corpus.py      load and validate markdown runbooks/postmortems
    chunking.py    split documents into heading-based chunks with a context header
    embeddings.py  dense vectors (fastembed bge-small, or an offline hash embedder)
    sparse.py      BM25 keyword vectors
    store.py       Qdrant: create, upsert, hybrid search
    cli.py         the `rc` command
    mcp_server.py  the `rc-mcp` MCP server (tools, resource, prompt)
"""

__version__ = "0.1.0"
