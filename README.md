# Ollama Cloud Gateway for Claude Desktop

This local server lets Claude Desktop use models included with your Ollama plan:

```text
Claude Desktop (Anthropic Messages API)
        -> http://127.0.0.1:15721
        -> protocol translation
        -> https://ollama.com/api/chat
```

Ollama is not an Anthropic API endpoint, so `https://ollama.com` cannot be entered directly as the
Claude gateway URL. Claude calls `/v1/messages`; Ollama expects `/api/chat`. `gateway.py` performs
that translation for normal responses, streaming responses, images, and client-side tool calls.

## Start

Python 3.9 or newer is the only dependency.

1. Keep your Ollama key in `.env`:

   ```dotenv
   OLLAMA_API_KEY=your-real-key
   ```

2. Start the gateway from this directory:

   ```sh
   python3 gateway.py
   ```

3. Confirm it is healthy:

   ```sh
   curl http://127.0.0.1:15721/health
   ```

## Claude Desktop settings

Open **Settings → Developer → Configure third-party inference** and use:

| Field | Value |
|---|---|
| Inference provider | `Gateway` |
| Gateway base URL | `http://127.0.0.1:15721` |
| Gateway API key | `ollama` |
| Gateway auth scheme | `bearer` |
| Credential kind | `Static API key` |
| Model discovery | On |

The key typed into Claude is only a local gateway password. It is not the Ollama API key. The real
Ollama key remains in `.env` and is added only to requests sent from the gateway to Ollama Cloud.

Model discovery exposes three convenient Claude-compatible routes first:

| Claude Desktop model | Default Ollama Cloud target |
|---|---|
| `claude-sonnet-4-6` | `kimi-k2.7-code` |
| `claude-opus-4-8` | `deepseek-v4-pro` |
| `claude-haiku-4-5-20251001` | `gpt-oss:20b` |

It also exposes a `claude-ollama-...` alias for every model returned by your Ollama account. Each
alias includes the `anthropic_family_tier` discovery metadata required by Claude Desktop, so all
currently available cloud models remain selectable. The displayed Haiku/Sonnet/Opus tier is only
a picker grouping; it does not imply that the Ollama model is an Anthropic model. Direct Ollama
model IDs are also accepted by the messages endpoint.

## Customize the routes

Copy any settings you want from `.env.example` into `.env`, for example:

```dotenv
GATEWAY_API_KEY=choose-a-different-local-password
OLLAMA_SONNET_MODEL=qwen3.5:397b
OLLAMA_OPUS_MODEL=glm-5.2
OLLAMA_HAIKU_MODEL=nemotron-3-nano:30b
```

Restart the gateway after changing `.env`.

## Verify

Run the offline suite:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile gateway.py
```

List live model aliases while the server is running:

```sh
curl http://127.0.0.1:15721/v1/models \
  -H 'Authorization: Bearer ollama'
```

## What was wrong with the previous setup

- Claude Desktop was pointed directly at `https://ollama.com`, so it tried Ollama as if it were an
  Anthropic gateway.
- The planned translation program, `ccrouter`, was not installed, so nothing listened on port
  `15721`.
- The model mappings in `ccrouter.toml` referred to older model IDs that are no longer in the live
  18-model list returned by the account.
- The Caddy certificate interception setup is unnecessary because the current Claude Desktop UI
  supports a gateway URL directly.

`Caddyfile`, `ccrouter.toml`, and `certs/` are retained only as legacy artifacts. Do not add an
`api.anthropic.com` hosts-file override or trust the custom certificate for this setup.

## Known compatibility limits

- Ollama does not implement Anthropic server-side tools, prompt caching, citations, Files API, or
  exact Anthropic token counting. Client-side function tools are translated.
- The token-count endpoint returns an estimate because Ollama Cloud does not expose an Anthropic
  tokenizer.
- Third-party inference features available in Claude Desktop can differ from those available when
  using Anthropic-hosted Claude models.
