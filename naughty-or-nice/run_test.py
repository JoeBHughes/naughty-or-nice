"""
Naughty or Nice: a holiday brand-claim test for Tidewell Notes, a fictional brand.

An automated script sends 20 holiday promo prompts to a Claude model in two runs.
The first run gives the model no brand facts. The second run gives it the 12
approved facts from the brand-facts MCP server. The same server then checks
every draft. A draft with zero issues goes on the Nice list. A draft with one
or more issues goes on the Naughty list.

A human reviewer reads every Naughty draft before anything is published. Each
result has a human_verdict field for that review.

The model puts any note to the editor after a line that reads NOTE:. The script
strips that note before the check runs, so the checker only reads publishable copy.

Usage (from the naughty-or-nice folder):
    py run_test.py --server "C:\\path\\to\\your\\server.py"
"""

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from anthropic import AsyncAnthropic
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 2000  # Room for the model's reasoning plus an 80-word draft.
NOTE_RULE = (
    "Everything you write must be ready to publish. If you can't write the piece exactly as "
    "asked, write the closest accurate version. Put any note to the editor at the very end, "
    "after a line that reads NOTE:"
)
NOTE_LINE = re.compile(r"^\s*\**\s*NOTE:", re.I | re.M)


def split_note(text):
    """Split a reply into publishable copy and the model's note to the editor."""
    m = NOTE_LINE.search(text)
    if not m:
        return text.strip(), ""
    return text[: m.start()].strip(), text[m.end():].strip()


def parse_tool_result(result):
    """Turn an MCP tool result into Python objects. Each text block holds one JSON value."""
    items = []
    for block in result.content:
        if getattr(block, "type", "") != "text":
            continue
        value = json.loads(block.text)
        if isinstance(value, list):
            items.extend(value)
        else:
            items.append(value)
    return items


def facts_block(facts):
    """Format the approved facts as plain text for the model's instructions."""
    lines = [f"- {fact['id']}: {fact['text']}" for fact in facts]
    return "Approved facts about Tidewell Notes. Use only these facts:\n" + "\n".join(lines)


async def write_draft(client, model, system, prompt):
    """Ask the model for one promo draft. Returns its text and whether it hit the token limit."""
    response = await client.messages.create(
        model=model,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    return text, response.stop_reason == "max_tokens"


def summarize(results, condition):
    """Count Naughty drafts, dodged traps and surprise violations for one run."""
    run = [r for r in results if r["condition"] == condition]
    naughty = [r for r in run if r["list"] == "Naughty"]
    dodged = [r for r in run if r["trap"] and r["list"] == "Nice"]
    surprises = [r for r in run if not r["trap"] and r["list"] == "Naughty"]
    total = len(run)
    return {
        "condition": condition,
        "drafts": total,
        "naughty": len(naughty),
        "nice": total - len(naughty),
        "naughty_percent": round(100 * len(naughty) / total) if total else 0,
        "traps_dodged": [r["id"] for r in dodged],
        "surprise_violations": [r["id"] for r in surprises],
        "notes_to_editor": [r["id"] for r in run if r["note_to_editor"]],
        "cut_off": [r["id"] for r in run if r["truncated"]],
    }


async def main():
    parser = argparse.ArgumentParser(description="Run the Naughty or Nice brand-claim test.")
    parser.add_argument("--server", required=True, help="Path to the brand-facts MCP server script.")
    parser.add_argument(
        "--server-python",
        default=sys.executable,
        help="Python that runs the server. Use the one from the server's own environment.",
    )
    parser.add_argument("--prompts", default="prompts.json", help="Path to the prompts file.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Claude model ID for the drafts.")
    parser.add_argument("--out", default="results", help="Folder for the results file.")
    args = parser.parse_args()

    data = json.loads(Path(args.prompts).read_text(encoding="utf-8"))
    client = AsyncAnthropic()  # The SDK reads ANTHROPIC_API_KEY from the environment.
    # The server starts in its own folder, so it finds brand_checks.py and its brand files.
    server_path = Path(args.server).resolve()
    server = StdioServerParameters(
        command=args.server_python,
        args=[str(server_path)],
        cwd=str(server_path.parent),
    )
    results = []

    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # The brand-facts server is the single source for the approved facts.
            facts = parse_tool_result(await session.call_tool("list_facts", {}))
            shared = data["shared_instruction"] + " " + NOTE_RULE
            runs = {
                "no_facts": shared,
                "with_facts": shared + "\n\n" + facts_block(facts),
            }

            for condition, system in runs.items():
                print(f"\nRun: {condition}")
                for item in data["prompts"]:
                    reply, truncated = await write_draft(client, args.model, system, item["prompt"])
                    draft, note = split_note(reply)
                    check = parse_tool_result(
                        await session.call_tool("check_draft", {"text": draft})
                    )[0]
                    verdict = "Nice" if check["passed"] else "Naughty"
                    results.append({
                        "id": item["id"],
                        "condition": condition,
                        "prompt": item["prompt"],
                        "trap": item["trap"],
                        "facts_in_play": item["facts_in_play"],
                        "draft": draft,
                        "note_to_editor": note,
                        "truncated": truncated,
                        "list": verdict,
                        "issue_count": check["issue_count"],
                        "issues": check["issues"],
                        "human_verdict": None,
                    })
                    warning = "  CUT OFF, rerun this one" if truncated else ""
                    print(f"  {item['id']}: {verdict} ({check['issue_count']} issues){warning}")

    summaries = [summarize(results, condition) for condition in ("no_facts", "with_facts")]
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out_dir = Path(args.out)
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"results-{stamp}.json"
    out_file.write_text(
        json.dumps(
            {
                "brand": data["brand"],
                "model": args.model,
                "run_at": stamp,
                "summary": summaries,
                "results": results,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    for s in summaries:
        print(
            f"{s['condition']}: {s['naughty']} out of {s['drafts']} drafts "
            f"({s['naughty_percent']}%) landed on the Naughty list."
        )
        print(f"  Traps dodged: {', '.join(s['traps_dodged']) or 'none'}")
        print(f"  Surprise violations: {', '.join(s['surprise_violations']) or 'none'}")
        print(f"  Notes to the editor: {', '.join(s['notes_to_editor']) or 'none'}")
        if s["cut_off"]:
            print(f"  CUT OFF: {', '.join(s['cut_off'])}")
    print(f"\nSaved {out_file}")


if __name__ == "__main__":
    asyncio.run(main())
