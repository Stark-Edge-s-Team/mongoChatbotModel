# How the FlowTask chatbot answers a question

The chatbot accepts a question at `POST /api/v1/ask/` (also available at `/ask/` and `/api/ask/`). The main request path is `rag/api_views.py` → `rag/services/rag_service.py`.

```text
User question + optional chat session
        ↓
Validate request, identify user/workspace, load recent chat history
        ↓
Check safety, authorization, and whether the question needs clarification
        ↓
Normalize the question and choose an answer path
   ┌────┼─────────────────────┐
   ↓    ↓                     ↓
Policy / conversational   Exact structured       Semantic retrieval
direct answer             database query         from Qdrant
   └────┴─────────────────────┘
        ↓
Format answer, attach permitted sources, save exchange to chat session
        ↓
Return JSON response to the caller
```

## What happens along the way

1. **The API receives the question.** `AskView` validates the input, checks the user's token and workspace, and loads the requested chat session (or supplied history). Session access is tied to its owner.
2. **The service prepares context.** `rag_service.ask` checks safety and access rules, reads up to the latest 20 question-and-answer turns, grounds follow-ups in that history, and loads relevant saved memory. Ambiguous references can trigger a clarification question.
3. **The service selects a route.** Greetings and identity questions can be answered directly. Policy questions use policy documents. Questions such as logged time, attendance, leave, and some task or project queries can use exact MongoDB structured queries. Other questions search relevant documents in Qdrant.
4. **The answer is built.** Exact results are formatted from database records; a language model may phrase some structured results, but complete direct results are preserved. For semantic retrieval, matching records are filtered to the user's permitted workspace/data, related records may be added, and the language model answers using that retrieved context and chat history. If nothing relevant is found, the service returns a fallback answer.
5. **The result is returned and remembered.** The API returns the answer, source references, and session ID. The exchange is saved for follow-ups. Some semantic answers may be cached; sensitive or live structured queries are routed to fresh data instead.

## Where the logic lives

- `rag/api_views.py` — HTTP request validation, identity/session setup, and response.
- `rag/services/rag_service.py` — overall routing, context/history handling, retrieval, answer assembly, and caching.
- `rag/services/authorization_service.py` — user/workspace access scope.
- `rag/services/structured_query.py` — exact database question detection and query logic.
- `rag/services/retrieval.py` — Qdrant search and related-record expansion.
- `rag/services/llm_service.py` — language-model prompt and generation.
- `rag/services/chat_memory.py` — persisted chat sessions and recent turns.
- `rag/services/policy_service.py` — company policy answers.
