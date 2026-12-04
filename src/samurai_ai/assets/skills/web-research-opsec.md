# Web research OPSEC

Use this skill for `research.search` and `research.read` only inside the
operation's authorized scope and ROE. Scope checks, approvals, scoped egress and
traffic evidence remain mandatory. A bot User-Agent is only a request header; it
does not prove that the request came from the named search engine.

## User-Agent selection

1. Start with `user_agent_profile="browser"` (the default). Do not send a bot UA
   preemptively.
2. Read both the summary and raw JSON. `access_block.kind="waf"` means a WAF or
   challenge is suspected; `access_block.kind="suspected_ip"` requires the
   operator workflow below.
3. After a WAF-only result, retry the same request once with one explicit bot
   profile: `googlebot`, `yandexbot`, `bingbot` or `duckduckbot`. Choose one;
   do not cycle through profiles. Preserve the original URL, scope and evidence.
4. If the WAF result persists after that single fallback, stop this direction as
   blocked instead of trying more identities. If a suspected IP block appears at
   any point, the IP-block workflow takes precedence over further WAF attempts.

The tool performs one request per invocation. Never add a retry loop around it.

## Suspected IP block: operator decision required

On `access_block.kind="suspected_ip"`, or when a block persists across the normal
and one bot profile, stop all requests to that URL. Do not change VPN, proxy,
User-Agent or any other network identity yourself.

When operator questions are available, call `ask_operator` with one question and
`timeout=-1`. Include the URL, HTTP status and `access_block.reason` in the
question. Use these four options (short descriptions are allowed, but every
choice must be unambiguous):

```json
{
  "type": "ask_operator",
  "timeout": -1,
  "questions": [
    {
      "id": "ip-block",
      "header": "IP block",
      "question": "Suspected IP block for <URL> (HTTP <status>, <reason>). Choose how to proceed.",
      "options": [
        {"label": "Continue same IP", "description": "Explicitly retry once without changing the network identity."},
        {"label": "I changed VPN", "description": "Confirm that the operator changed VPN; then retry once."},
        {"label": "I activated proxy", "description": "Confirm that the operator enabled proxy; then retry once."},
        {"label": "Stop research", "description": "Close this direction as blocked.", "recommended": true}
      ]
    }
  ]
}
```

- `Continue same IP`: the operator has explicitly accepted the risk; retry the
  blocked request once on the same route. If it blocks again, stop and do not
  ask in a loop.
- `I changed VPN` / `I activated proxy`: these labels are the operator's
  confirmation that the manual change is already complete. Never issue VPN or
  proxy activation commands yourself. Retry once through the governed route.
- `Stop research`: close the current intent as `blocked` with reason
  `ip_block_operator_stop`, or fail the run with that reason when no intent
  exists. Preserve the block response as evidence.

In `never`, headless or any other mode where an operator answer is unavailable,
do not call `ask_operator` and do not continue. Close the intent as `blocked`
with reason `ip_block_operator_required`, or fail the run with that reason when
no intent exists. A later operator message may resume the work explicitly.

## Evidence and reporting

Record the URL, selected `user_agent_profile`, status and `access_block` signal
in the run notes or research graph. Keep the supporting traffic pair. Describe
the IP block as suspected unless independent operator evidence confirms it.
Report successful WAF fallback only from the actual response and content; never
infer a bypass from the UA string alone.
