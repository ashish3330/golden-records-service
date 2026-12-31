# AI usage

**Tools.** Claude Code (Opus) in the terminal: profiling the exports for data issues, scaffolding the FastAPI and
SQLite service, drafting tests, the README and first drafts of these notes.

**Rejected output.** Claude reported the first build as finished, but it had no API rate limiting, even though
`metadata.json` documents a 10 requests/s limit with 429s. I rejected it and had a token-bucket limiter added.
I also didn't accept "unit tests pass" as done. I asked for the service to be run end to end and attacked with
malformed input. That found bugs, e.g. a 500 when `care_manager` wasn't a string, and junk gap codes stored as
measures. I had Claude fix each one with a regression test.

**Done myself.** Set the scope, reviewed every change, chose the deployment (Render free tier) and its trade-offs,
and decided the scaling approach: gateway, load balancer, horizontal replicas and a shared Redis rate limit.
