# Knowledge bases (RAG): LocalKB and PlatformKB

Read this before giving an agent documents to answer from: building a knowledge base, choosing
search and an embedder, or wiring retrieval into an agent as a tool. Scoring retrieval quality is in
`evals.md` (`faithfulness`, `context_precision` ...).

## LocalKB

```signature
fastaiagent.kb.LocalKB(name=, path=, embedder=, chunk_size=, chunk_overlap=, persist=, search_type=, index_type=, alpha=, vector_store=, keyword_store=, metadata_store=, description=)
fastaiagent.kb.LocalKB.add(path_or_text, metadata=)
fastaiagent.kb.LocalKB.search(query, top_k=)
fastaiagent.kb.LocalKB.as_tool()
```

- **Install the extra first:** `pip install "fastaiagent[kb]"` (FAISS, fastembed, the PDF engine).
  The default `search_type="hybrid"` and `"vector"` need FAISS: without the extra the first
  `add()` raises `ModuleNotFoundError` naming the extra. `search_type="keyword"` (BM25) needs no
  extra and no embedder: right for exact codes and ids, and for offline tests.
- `add()` takes raw text, a file (`.txt`, `.md`, `.pdf`) or a folder (recursive). **A path that
  does not exist is added as text**, not an error: check the path before you add it.
- It returns the number of chunks added. Chunks are 512 characters with 50 overlap by default.
- `persist=True` (default) stores the KB under `.fastaiagent/kb/<name>/` and reloads it on the
  next `LocalKB(name=...)`: build once, don't re-add on every start (that duplicates chunks).
  `persist=False` for tests and throwaway content.
- `search(query, top_k=5)` returns `SearchResult`s, best first: `.score` and `.chunk.content`,
  `.chunk.metadata`. There is no metadata filter: keep one KB per domain instead. An empty KB
  returns `[]`. A hybrid score is a rank fusion, not a threshold; don't gate answers on it.
- `alpha` (hybrid only, default 0.7) weights vector against keyword; lower it for text full of
  codes and ids.
- `LocalKB` is synchronous. Qdrant or Chroma backends: <https://docs.fastaiagent.net/knowledge-base/backends/>.

## The embedder decides what "similar" means

- Unset, the KB picks fastembed (the `[kb]` extra), else OpenAI embeddings (needs
  `OPENAI_API_KEY`), else `SimpleEmbedder`, a hashing embedder for tests that has no notion of
  meaning. That last fallback logs a warning (1.110.0); if you see it, install the extra or pass
  `embedder=`. Production: `embedder=OpenAIEmbedder(model="text-embedding-3-small")` or
  `FastEmbedEmbedder(...)` (both `from fastaiagent.kb.embedding import ...`).
- The embedder is part of the index: reopening a KB with an embedder of another dimension raises
  `ValueError`; one of the same dimension but another model silently gives poor results. Rebuild
  the KB when you change the embedder.

## Give it to an agent

`kb.as_tool()` is a tool named `search_<name>` with `query` and `top_k` arguments; it returns the
hits as text. Set `description=` on the KB: the tool's description becomes "Search the '<name>'
knowledge base: <description>", which is how the model picks between several KBs. It is
recorded as `side_effecting` (the safe default; `as_tool()` has no `replay_class` argument), so a
replay reuses the recorded search results.

```python
from fastaiagent import Agent
from fastaiagent.kb import LocalKB
from fastaiagent.testing import FunctionModel

kb = LocalKB(name="policies", persist=False, search_type="keyword",
             description="refund and shipping policies")
kb.add("Refund policy: returns are accepted within 30 days of purchase.")
kb.add("Shipping: orders arrive in 3-5 business days.")
assert "30 days" in kb.search("refund", top_k=1)[0].chunk.content

search = kb.as_tool()
assert search.name == "search_policies"


def route(messages):
    last = messages[-1]
    if last.role.value == "tool":
        return f"Per policy: {last.content}"
    return "", [{"name": "search_policies", "arguments": {"query": "refund"}}]


agent = Agent(name="support", llm=FunctionModel(route), tools=[search])
assert "30 days" in agent.run("Can I return this?").output
```

- Tell the agent in its system prompt to search before answering and to say when nothing was
  found. Retrieval is a tool call the model may skip; an eval with `faithfulness` or the
  trajectory scorers shows whether it searched (`evals.md`).
- Several KBs: one `LocalKB` each, `tools=[kb_a.as_tool(), kb_b.as_tool()]`, each with its own
  `description=`.

## PlatformKB (hosted on a FastAIAgent platform)

```signature
fastaiagent.PlatformKB(kb_id, name=, description=)
```

- Needs `fa.connect(...)` first (rule 1) and a key with access to the KB. Same
  `search(query, top_k=)` and `as_tool()` as `LocalKB`, plus `asearch()`; retrieval (hybrid,
  reranking) runs on the platform, so nothing is indexed locally.
- Without `name=`, the tool is `search_<kb_id>`; pass a `name` and a `description`.

Full guide: <https://docs.fastaiagent.net/knowledge-base/>; what retrieval does not do for you:
<https://docs.fastaiagent.net/knowledge-base/kb-boundaries/>.
