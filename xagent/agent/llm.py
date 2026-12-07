"""Optional LLM polish: rewrite a grounded template draft in a warmer WhatsApp tone.

Deliberately narrow. The LLM never sees raw partner data and never decides anything; it receives
the finished draft plus the allowed dates, and its output must pass the same grounding check as
the template or it is thrown away. Off unless XAGENT_LLM=1 and the anthropic SDK + credentials
exist, so the system (and evals) work fully offline.
"""
import os

MODEL = os.environ.get("XAGENT_MODEL", "claude-opus-5-5")
PRICE_PER_MTOK = {  # USD (input, output), first-party API
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

SYSTEM_PROMPT = """You rewrite customer-support replies for Xindus, which ships parcels from Indian sellers to US consumers.
Rewrite the draft so it reads naturally on WhatsApp: warm, short, plain English.
Keep every fact exactly as given: the same dates (in the same "Thu, Dec 3" format), amounts, shipment numbers, carrier names and next steps.
Add nothing that is not in the draft, especially dates, reasons, refunds, compensation or promises.
If the draft says something is unknown, keep saying it is unknown.
Return only the rewritten message."""


def enabled():
    if os.environ.get("XAGENT_LLM") != "1":
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    return True


def cost_usd(model, input_tokens, output_tokens):
    input_price, output_price = PRICE_PER_MTOK.get(model, PRICE_PER_MTOK["claude-opus-5-5"])
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


def polish(draft):
    """Returns {"text", "input_tokens", "output_tokens", "cost_usd", "model"} or None on any failure."""
    import anthropic

    client = anthropic.Anthropic(timeout=8.0, max_retries=1)
    try:
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": "Draft:\n" + draft}],
        )
    except anthropic.APIError:
        return None   # the template draft is already a complete, grounded answer
    if response.stop_reason == "refusal":
        return None
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        return None
    usage = response.usage
    return {"text": text, "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "cost_usd": cost_usd(MODEL, usage.input_tokens, usage.output_tokens), "model": MODEL}
