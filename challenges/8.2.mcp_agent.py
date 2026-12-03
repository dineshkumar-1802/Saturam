import argparse
import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import OpenAI

load_dotenv()

SYSTEM_PROMPT = (
    "You are Desk, the customer-operations assistant for Meridian Supply Co. "
    "Today's date is 2026-11-26. Use the dynamically discovered MCP tools to answer "
    "questions accurately and complete tasks."
)


def get_openai_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


async def run_mcp_agent(task: str, config_path: str, model: str, max_steps: int = 8):
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    client = get_openai_client()

    async with AsyncExitStack() as stack:
        tool_to_session: dict[str, ClientSession] = {}
        openai_tools = []

        # Connect to all configured MCP servers and discover their tools
        for srv in cfg["servers"]:
            params = StdioServerParameters(command=srv["command"], args=srv["args"])
            read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await session.initialize()

            listed = await session.list_tools()
            for t in listed.tools:
                tool_to_session[t.name] = session
                openai_tools.append({
                    "type": "function",
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.inputSchema,
                })

        print(f"Discovered {len(openai_tools)} MCP tools: {list(tool_to_session.keys())}\n")

        history = [{"role": "user", "content": task}]
        for step in range(1, max_steps + 1):
            resp = client.responses.create(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=history,
                tools=openai_tools,
            )
            calls = [item for item in resp.output if item.type == "function_call"]
            print(f"--- Step {step} | tokens: +{resp.usage.input_tokens} in / +{resp.usage.output_tokens} out ---")

            if not calls:
                print("\n=== FINAL ANSWER ===")
                print(resp.output_text)
                return

            history.extend(resp.output)
            for call in calls:
                args = json.loads(call.arguments) if call.arguments else {}
                session = tool_to_session[call.name]
                mcp_result = await session.call_tool(call.name, arguments=args)
                output_text = "\n".join(c.text for c in mcp_result.content if hasattr(c, "text"))
                print(f"  [MCP TOOL] {call.name}({call.arguments}) -> {len(output_text)} chars")
                history.append({
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": output_text,
                })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("task", type=str)
    parser.add_argument("--config", default="mcp_servers.json")
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()
    asyncio.run(run_mcp_agent(args.task, args.config, args.model))


if __name__ == "__main__":
    main()