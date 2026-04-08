#!/usr/bin/env python3
"""
Baseline inference script for the SQL Debug Environment.

Runs all 3 tasks using an OpenAI-compatible LLM to iteratively fix broken SQL.
Talks to the environment server via WebSocket (the standard OpenEnv protocol).

Logs follow the OpenEnv format:
  [START] task=<name> env=<benchmark> model=<model>
  [STEP]  step=<n> action=<query> reward=<score> done=<bool> error=<msg>
  [END]   success=<bool> steps=<n> score=<best> rewards=<r1,r2,...>

Required environment variables (set before running):
  HF_TOKEN      — your HuggingFace / NVIDIA API key (no default — must be set)
  API_BASE_URL  — OpenAI-compatible endpoint (defaults to NVIDIA NIM)
  MODEL_NAME    — model identifier (defaults to meta/llama-3.3-70b-instruct)
  ENV_URL       — environment server URL (default: http://localhost:7860)
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import sys
import traceback

from openai import OpenAI

# ── config ──────────────────────────────────────────────────────────

API_BASE_URL = os.getenv("API_BASE_URL", "https://integrate.api.nvidia.com/v1")
MODEL_NAME = os.getenv("MODEL_NAME", "meta/llama-3.3-70b-instruct")
HF_TOKEN = os.getenv("HF_TOKEN")                  # no default — required at runtime
LOCAL_IMAGE_NAME = os.getenv("LOCAL_IMAGE_NAME")   # optional

ENV_URL = os.getenv("ENV_URL", "http://localhost:7860")

BENCHMARK_NAME = "sql-debug-env"
TASK_IDS = ["fix_syntax", "fix_join", "optimize_query"]
MAX_STEPS = 8

# All LLM calls go through the OpenAI client
llm = OpenAI(
    base_url=API_BASE_URL,
    api_key=HF_TOKEN or "sk-placeholder",
)


# ── WebSocket environment client ───────────────────────────────────
#
# Self-contained WS client — no dependency on the sql_debug_env package.
# Uses the openenv WS protocol: {"type": "reset"|"step"|"state", "data": {...}}
# Handles SSL properly via certifi so it works with HF Spaces (https).

def _make_ws_url(base_url: str) -> str:
    """Convert http(s):// URL to ws(s):// for WebSocket."""
    url = base_url.rstrip("/")
    if url.startswith("https://"):
        return url.replace("https://", "wss://", 1) + "/ws"
    elif url.startswith("http://"):
        return url.replace("http://", "ws://", 1) + "/ws"
    elif url.startswith("ws://") or url.startswith("wss://"):
        return url + "/ws"
    return "ws://" + url + "/ws"


def _get_ssl_context(ws_url: str):
    """Build an SSL context with certifi certs if connecting via wss://."""
    if not ws_url.startswith("wss://"):
        return None
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class SimpleWSEnv:
    """Minimal WebSocket client for OpenEnv environments.

    Usage:
        async with SimpleWSEnv(env_url) as env:
            obs = await env.reset(task_id="fix_syntax")
            obs = await env.step(query="SELECT ...")
    """

    def __init__(self, base_url: str):
        self._ws_url = _make_ws_url(base_url)
        self._ssl = _get_ssl_context(self._ws_url)
        self._ws = None

    async def connect(self):
        import websockets
        self._ws = await websockets.connect(
            self._ws_url,
            ssl=self._ssl,
            open_timeout=30,
            close_timeout=10,
            ping_interval=20,
            ping_timeout=20,
        )
        return self

    async def close(self):
        if self._ws:
            await self._ws.close()
            self._ws = None

    async def __aenter__(self):
        return await self.connect()

    async def __aexit__(self, *args):
        await self.close()

    async def _send_recv(self, msg: dict) -> dict:
        """Send a message and receive the response."""
        assert self._ws is not None, "Not connected"
        await self._ws.send(json.dumps(msg))
        raw = await asyncio.wait_for(self._ws.recv(), timeout=60)
        return json.loads(raw)

    def _flatten_response(self, resp: dict) -> dict:
        """Flatten the nested OpenEnv WS response into a single dict.

        The WS protocol returns:
            {"type": "observation", "data": {"observation": {...}, "reward": X, "done": Y}}
        We flatten to:
            {"task_id": ..., "broken_query": ..., "reward": X, "done": Y, ...}
        """
        data = resp.get("data", resp)
        obs = data.get("observation", {})
        # Merge observation fields with top-level reward/done
        flat = {**obs}
        if "reward" in data:
            flat["reward"] = data["reward"]
        if "done" in data:
            flat["done"] = data["done"]
        return flat

    async def reset(self, **kwargs) -> dict:
        """Reset the environment. Returns flattened observation dict."""
        resp = await self._send_recv({"type": "reset", "data": kwargs})
        if resp.get("type") == "error":
            raise RuntimeError(f"Reset error: {resp.get('data', {}).get('message', resp)}")
        return self._flatten_response(resp)

    async def step(self, query: str) -> dict:
        """Take a step with the given SQL query. Returns flattened observation dict."""
        resp = await self._send_recv({"type": "step", "data": {"query": query}})
        if resp.get("type") == "error":
            raise RuntimeError(f"Step error: {resp.get('data', {}).get('message', resp)}")
        return self._flatten_response(resp)


# ── prompts ─────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are an expert SQL developer. You'll receive a broken or slow SQL query \
along with the database schema. Your job is to fix it.

Rules:
1. Return ONLY the corrected SQL — no explanations, no markdown, nothing else.
2. Must be valid SQLite SQL.
3. Keep the original intent (same columns, same ordering) unless fixing it requires changes.
4. For optimization tasks: prefer CTEs and JOINs over correlated subqueries.\
"""


def build_user_prompt(obs: dict, history: list[dict]) -> str:
    """Assemble the prompt from the current observation + recent history."""
    parts = [
        f"## Task: {obs.get('task_id', '?')}",
        f"\n## Schema\n{obs.get('schema_description', '')}",
        f"\n## Broken Query\n```sql\n{obs.get('broken_query', '')}\n```",
        f"\nExpected row count: {obs.get('expected_row_count', '?')}",
    ]

    if obs.get("error_message"):
        parts.append(f"\n## Error from last attempt\n{obs['error_message']}")

    if obs.get("result_preview"):
        preview = json.dumps(obs["result_preview"][:5], indent=2)
        parts.append(f"\n## Last result (first 5 rows)\n```json\n{preview}\n```")
        parts.append(f"Rows returned: {obs.get('current_row_count', '?')}")

    if obs.get("hint"):
        parts.append(f"\n## Hint\n{obs['hint']}")

    # Show the last few attempts so the model doesn't repeat mistakes
    if history:
        parts.append("\n## Previous attempts")
        for h in history[-3:]:
            parts.append(f"- Step {h['step']}: reward={h['reward']:.2f}")
            if h.get("error"):
                parts.append(f"  Error: {h['error']}")
            parts.append(f"  Query: {h['query'][:200]}...")

    parts.append("\nReturn the fixed SQL query. Nothing else.")

    return "\n".join(parts)


# ── main loop ───────────────────────────────────────────────────────

async def run_task(env: SimpleWSEnv, task_id: str) -> dict:
    """Run one task end-to-end and return a summary."""
    print(f"[START] task={task_id} env={BENCHMARK_NAME} model={MODEL_NAME}")

    try:
        obs = await env.reset(task_id=task_id)
    except Exception as e:
        print(f"[STEP] step=1 action=RESET_FAILED reward=0.00 done=true error={e}")
        print(f"[END] success=false steps=0 score=0.00 rewards=")
        return {"task_id": task_id, "success": False, "steps": 0, "score": 0.0, "rewards": []}

    history: list[dict] = []
    rewards: list[float] = []
    done = False
    best_score = 0.0
    steps_taken = 0

    for step in range(1, MAX_STEPS + 1):
        if done:
            break

        user_msg = build_user_prompt(obs, history)
        msgs = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]

        # Ask the LLM for a fix
        try:
            resp = llm.chat.completions.create(
                model=MODEL_NAME,
                messages=msgs,
                temperature=0.0,
                max_tokens=1024,
            )
            query = resp.choices[0].message.content.strip()

            # Strip markdown fences if the model can't help itself
            if query.startswith("```"):
                lines = query.split("\n")
                query = "\n".join(l for l in lines if not l.strip().startswith("```"))
                query = query.strip()
        except Exception as e:
            # If the LLM call fails, submit the broken query so the env still
            # gets a real step (and we get a real reward in the logs).
            query = obs.get("broken_query", "SELECT 1")

        # Send the query to the environment
        try:
            step_result = await env.step(query)
            reward = step_result.get("reward") or 0.0
            if isinstance(reward, bool):
                reward = float(reward)
            done = step_result.get("done", False)
            error_msg = step_result.get("error_message")
            obs = step_result  # Update observation for next round
        except Exception as e:
            reward = 0.0
            done = False
            error_msg = str(e)

        rewards.append(reward)
        best_score = max(best_score, reward)
        steps_taken = step

        history.append({
            "step": step,
            "query": query,
            "reward": reward,
            "error": error_msg,
        })

        err_display = error_msg if error_msg else "null"
        query_short = query.replace("\n", " ")[:100]
        print(
            f"[STEP] step={step} action={query_short} "
            f"reward={reward:.2f} done={str(done).lower()} error={err_display}"
        )

    # optimize_query requires the efficiency bonus too (threshold 0.95)
    threshold = 0.95 if task_id == "optimize_query" else 0.89
    success = best_score >= threshold
    rewards_str = ",".join(f"{r:.2f}" for r in rewards)
    print(
        f"[END] success={str(success).lower()} steps={steps_taken} "
        f"score={best_score:.2f} rewards={rewards_str}"
    )

    return {
        "task_id": task_id,
        "success": success,
        "steps": steps_taken,
        "score": best_score,
        "rewards": rewards,
    }


async def async_main():
    """Run all tasks and print a summary."""
    try:
        async with SimpleWSEnv(ENV_URL) as env:
            results = []
            for task_id in TASK_IDS:
                result = await run_task(env, task_id)
                results.append(result)
                print()
    except Exception as e:
        print(f"[ERROR] Failed to connect to environment at {ENV_URL}: {e}")
        traceback.print_exc()
        return

    # Print overall results
    total = sum(r["score"] for r in results)
    solved = sum(1 for r in results if r["success"])
    print(
        f"=== DONE: {solved}/{len(results)} solved, "
        f"total score: {total:.2f}/{len(results):.2f} ==="
    )


def main():
    """Entry point — always exits 0 to avoid validator treating partial scores as crashes."""
    try:
        asyncio.run(async_main())
    except Exception as e:
        print(f"[ERROR] Unhandled exception in main: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()
