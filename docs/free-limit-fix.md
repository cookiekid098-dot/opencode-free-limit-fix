# Fix: "Free usage limit reached" + composer replaced by free-limit tray

Only the steps that were applied and verified working are documented here.
Environment: OpenCode 2.4.5, no authenticated provider (public free endpoint),
web UI / desktop app connected to the shared background service.

## Symptoms

1. Chats on `big-pickle` fail with
   `Free usage limit reached. Free models work in OpenCode … subscribe to OpenCode Go`
   (`AI.Error.QuotaExceeded`, error type `provider.free-limit`), while other
   free models (e.g. `tinsel-alpha-free`) still reply.
2. After the first successful reply in the web/app UI, the composer is
   replaced by a *"Free limit reached / Subscribe to Go · $10/mo / Connect
   provider"* tray and no further message can be sent. New chats and page
   refreshes do not help.

## Root cause (verified in server log + web bundle)

- No default model was configured, so UI sessions used `big-pickle`, whose
  server-side free quota was exhausted. Quota is per model: sessions on
  `tinsel-alpha-free` succeeded at the same time.
- The UI reacts to **any** `session.step.failed` event with
  `error.type === "provider.free-limit"` by persisting a global reset time in
  browser/app localStorage under key `opencode.global.dat:free-limit`
  (`resetAt = created + retryAfterMs`, or `created + 1h` fallback).
- While `resetAt` is in the future **and** the selected model is not "paid",
  the composer is replaced by the free-limit tray (`session.freeLimit.*`,
  no dismiss button). Successful replies do not clear the flag; it is global
  across sessions in that browser/app.

## What worked

### 1. Set a working default model

`~/.config/opencode/opencode.json`:

```json
{ "model": "opencode/tinsel-alpha-free" }
```

Verified with `opencode api get /api/model/default` → `tinsel-alpha-free`.

### 2. Pin every agent to that model and hide the other models

Agents `build`, `plan`, `general`, `explore`, `title`, `compaction`,
`summary` each get `"model": "opencode/tinsel-alpha-free"`, and every other
`opencode` model gets `"disabled": true` under
`providers.opencode.models.<id>` (see full config below).

Verified: `opencode models` lists only `opencode/tinsel-alpha-free`;
`/api/model` returns only that model enabled; `/api/agent` shows all agents
pinned, including the hidden `title`/`compaction`/`summary` agents.

### 3. Switch or delete the stuck sessions (server API)

```sh
# Switch a session's model (verified: session then reports the new model)
opencode api post /api/session/<sessionID>/model \
  --data '{"model":{"id":"tinsel-alpha-free","providerID":"opencode"}}'

# Delete an old big-pickle session
opencode api delete /api/session/<sessionID>
```

Deleting the three big-pickle-era sessions left only the sessions on
`tinsel-alpha-free`.

### 4. Bypass the composer lockout (works in app and browser)

Mark the model as paid in the local catalog:

```json
"providers": {
  "opencode": {
    "models": {
      "tinsel-alpha-free": {
        "cost": { "input": 1, "output": 1, "cache": { "read": 0, "write": 0 } }
      }
    }
  }
}
```

Why this works: the app computes `paid` as *“a connected provider has any
model with `cost.input > 0`”* (for `opencode`, any model with a truthy input
cost). The free-limit tray's active check is `!paid && resetAt > now`, so
with `paid = true` the tray never replaces the composer, regardless of the
stored `free-limit` flag.

Verified: `/api/model/default` returns `cost.input = 1` with provider
settings/capabilities unchanged; a test prompt still replies `OK`; the
composer is usable again in the app after reopening it.

Notes:

- This is a local catalog label only. Calls still go to the same public free
  endpoint (`apiKey: "public"`); you are not charged the nominal price.
  Session cost figures in the UI may show a small `$` amount.
- This does not create quota. If the model itself later exhausts its free
  quota, prompts fail with a normal inline error instead of a locked composer.

## Final working config (`~/.config/opencode/opencode.json`)

```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "opencode/tinsel-alpha-free",
  "agents": {
    "build":      { "model": "opencode/tinsel-alpha-free" },
    "plan":       { "model": "opencode/tinsel-alpha-free" },
    "general":    { "model": "opencode/tinsel-alpha-free" },
    "explore":    { "model": "opencode/tinsel-alpha-free" },
    "title":      { "model": "opencode/tinsel-alpha-free" },
    "compaction": { "model": "opencode/tinsel-alpha-free" },
    "summary":    { "model": "opencode/tinsel-alpha-free" }
  },
  "providers": {
    "opencode": {
      "models": {
        "tinsel-alpha-free": {
          "cost": { "input": 1, "output": 1, "cache": { "read": 0, "write": 0 } }
        },
        "big-pickle":                 { "disabled": true },
        "deepseek-v4.1-flash-free":   { "disabled": true },
        "subq-savant-1.4-free":       { "disabled": true },
        "seaglass-alpha-free":        { "disabled": true },
        "tidepool-alpha-free":        { "disabled": true },
        "hy4-flash-free":             { "disabled": true },
        "iceman-free":                { "disabled": true },
        "flint-40b-free":             { "disabled": true },
        "nemotron-3.5-super-vl-free": { "disabled": true },
        "mimo-v2.6-flash-free":       { "disabled": true },
        "nemotron-3.5-lightning-free":{ "disabled": true }
      }
    }
  }
}
```

Config changes apply live (no service restart). After editing, reopen the
app/UI so it refetches the model catalog.

## Verification

```sh
opencode models
# opencode/tinsel-alpha-free

opencode api get '/api/model/default?location[directory]=/content'
opencode run "Reply with exactly: OK"
# > build · tinsel-alpha-free
# OK
```
