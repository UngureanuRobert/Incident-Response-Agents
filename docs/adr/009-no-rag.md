# ADR-009: No RAG

**Status:** accepted

Knowledge about failure modes lives in a structured taxonomy, typed signals and fault signatures, not in retrieved documents. The
agents' context comes from tools over live (or recorded) telemetry. A runbook vector store would add a component without improving
anything the benchmark measures.
