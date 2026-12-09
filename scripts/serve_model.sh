#!/bin/sh
# Serve the understanding model locally: an open-source model from Hugging Face behind an OpenAI-compatible API.
#   brew install llama.cpp        (or build llama.cpp; in production run the same model on vLLM/TGI and point
#                                  XAGENT_LLM_URL at it - the agent only speaks /v1/chat/completions)
#   sh scripts/serve_model.sh     first run downloads ~2.5 GB, then:
#   XAGENT_LLM_URL=http://127.0.0.1:8088 python3 web/server.py
set -e
exec llama-server -hf "${XAGENT_LLM_HF:-unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_K_M}" \
  --host 127.0.0.1 --port "${XAGENT_LLM_PORT:-8088}" -c 4096 --jinja
