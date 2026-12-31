# AI usage

**Tools.** Claude Code (Opus) in the terminal: profiling the exports for data issues, scaffolding the FastAPI and
SQLite service, drafting tests, the README and first drafts of these notes.

**Rejected output.** Claude reported the first build as finished, but it had no API rate limiting, even though
`metadata.json` documents a 10 requests/s limit with 429s. I rejected it and had a token-bucket limiter added.
I didn't accept "unit tests pass" as done: I ran QA rounds (end-to-end runs, malformed input, proxy and
public-URL review) that found 12 more bugs, including a phone opt-out being undone by a lagging vendor snapshot and
a spoofable rate limit. I had Claude fix each with a regression test (README, "QA findings").

**Done myself.** Set the scope, reviewed every change, chose the deployment (Render free tier) and its trade-offs,
and decided the scaling approach: gateway, load balancer, horizontal replicas and a shared Redis rate limit.
