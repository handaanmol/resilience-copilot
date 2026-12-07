"""Multi-agent workflow on Claude that answers on-call questions using the local MCP server.

Flow (see docs/user-journey.md, "Layer 3"):
    router        (Haiku)   classify: triage | lookup | history | out_of_scope          -> routing
    orchestrator  (Sonnet)  plan 1-3 search angles                                      -> orchestrator-workers
    retriever x N (Haiku)   rewrite + search + follow links, via MCP tools, in parallel -> parallelization
    analyst       (Sonnet)  connect incidents <-> runbooks into structured findings
    writer        (Sonnet)  draft the 3-part on-call answer with citations
    reviewer      (Sonnet)  check grounding; send feedback to the writer (max 2 rounds) -> evaluator-optimizer

Modules:
    llm.py        Claude client wrapper: model ids, prices, tracing, typed (structured) calls
    mcp_tools.py  MCP client that exposes the rc-mcp tools to Claude
    roles.py      one function per agent, with its system prompt and output schema
    pipeline.py   wires the agents together: `answer(question)`
"""
