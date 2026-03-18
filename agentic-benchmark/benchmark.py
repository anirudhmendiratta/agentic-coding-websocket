#!/usr/bin/env python3
"""
Agentic coding benchmark: HTTP vs WebSocket vs WebSocket (parallel)
using the OpenAI Responses API.

Simulates a multi-turn agentic coding workflow where the model reads files,
proposes edits, runs commands, and iterates — measuring TTFT, bytes on the
wire, and total wall-clock time for each approach.

Key architectural difference being measured:
  - HTTP: Must resend the full conversation context each turn (no server-side
    state between requests). Each turn is an independent POST.
  - WebSocket: Uses previous_response_id with store=False. The server keeps
    the previous response in connection-local memory, so each turn only sends
    incremental input (tool outputs). This is the primary advantage.

Three cells:
  1. HTTP Responses API (stream=True, full context resent each turn)
  2. WebSocket Responses API (persistent connection, incremental input)
  3. WebSocket Responses API with parallel connections (one per concurrent task)

Usage:
    source .venv/bin/activate
    export OPENAI_API_KEY=sk-...
    python agentic-benchmark/benchmark.py [--model gpt-4o-mini] [--runs 3]
"""

import argparse
import json
import os
import sys
import time
import threading
from dataclasses import dataclass, field
from typing import Optional

import openai
import websocket

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_MODEL = "gpt-4o-mini"

# Simulated tools that a coding agent would use
TOOLS = [
    {
        "type": "function",
        "name": "read_file",
        "description": "Read the contents of a file at the given path.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute file path to read"}
            },
            "required": ["path"],
        },
    },
    {
        "type": "function",
        "name": "write_file",
        "description": "Write content to a file, creating or overwriting it.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute file path to write"},
                "content": {"type": "string", "description": "File content to write"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "type": "function",
        "name": "run_command",
        "description": "Run a shell command and return stdout/stderr.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute"}
            },
            "required": ["command"],
        },
    },
    {
        "type": "function",
        "name": "list_directory",
        "description": "List files and directories at the given path.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path to list"}
            },
            "required": ["path"],
        },
    },
    {
        "type": "function",
        "name": "search_codebase",
        "description": "Search for a pattern across files in the codebase.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Search pattern (regex)"},
                "path": {"type": "string", "description": "Directory to search in"},
            },
            "required": ["pattern"],
        },
    },
]

# Simulated tool responses — realistic file contents / command outputs
TOOL_RESPONSES = {
    "read_file": lambda args: json.dumps({
        "content": f"""// src/{args.get('path', 'unknown').split('/')[-1]}
import {{ useState, useEffect }} from 'react';
import {{ fetchUsers, updateUser, deleteUser }} from '../api/users';
import {{ UserTable }} from '../components/UserTable';
import {{ Pagination }} from '../components/Pagination';

export function UserManagement() {{
  const [users, setUsers] = useState([]);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [sortField, setSortField] = useState('name');
  const [sortOrder, setSortOrder] = useState('asc');

  useEffect(() => {{
    loadUsers();
  }}, [page, sortField, sortOrder]);

  async function loadUsers() {{
    setLoading(true);
    try {{
      const data = await fetchUsers({{ page, sortField, sortOrder }});
      setUsers(data.users);
    }} catch (err) {{
      setError(err.message);
    }} finally {{
      setLoading(false);
    }}
  }}

  async function handleDelete(userId) {{
    await deleteUser(userId);
    loadUsers();
  }}

  async function handleUpdate(userId, updates) {{
    await updateUser(userId, updates);
    loadUsers();
  }}

  return (
    <div className="user-management">
      {{error && <div className="error">{{error}}</div>}}
      <UserTable
        users={{users}}
        loading={{loading}}
        onDelete={{handleDelete}}
        onUpdate={{handleUpdate}}
        sortField={{sortField}}
        sortOrder={{sortOrder}}
        onSort={{(field) => {{
          if (field === sortField) {{
            setSortOrder(prev => prev === 'asc' ? 'desc' : 'asc');
          }} else {{
            setSortField(field);
            setSortOrder('asc');
          }}
        }}}}
      />
      <Pagination page={{page}} onPageChange={{setPage}} />
    </div>
  );
}}""",
        "size": 1247,
        "encoding": "utf-8",
    }),
    "write_file": lambda args: json.dumps({"success": True, "bytes_written": len(args.get("content", ""))}),
    "run_command": lambda args: json.dumps({
        "stdout": f"$ {args.get('command', '')}\n"
                  + ("PASS src/components/UserTable.test.tsx (3.2s)\n"
                     "  ✓ renders user rows (45ms)\n"
                     "  ✓ handles sort click (23ms)\n"
                     "  ✓ calls onDelete handler (18ms)\n"
                     "  ✓ calls onUpdate handler (21ms)\n"
                     "  ✗ handles empty user list (12ms)\n"
                     "    Expected: <EmptyState />\n"
                     "    Received: <div />\n\n"
                     "Tests: 4 passed, 1 failed, 5 total\n"
                     if "test" in args.get("command", "")
                     else "src/pages/UserManagement.tsx\n"
                          "src/components/UserTable.tsx\n"
                          "src/api/users.ts\n"
                          "src/types/user.ts\n"),
        "stderr": "",
        "exit_code": 1 if "test" in args.get("command", "") else 0,
    }),
    "list_directory": lambda args: json.dumps({
        "entries": [
            {"name": "UserManagement.tsx", "type": "file", "size": 1247},
            {"name": "UserTable.tsx", "type": "file", "size": 892},
            {"name": "UserTable.test.tsx", "type": "file", "size": 634},
            {"name": "Pagination.tsx", "type": "file", "size": 445},
            {"name": "EmptyState.tsx", "type": "file", "size": 198},
            {"name": "api/", "type": "directory"},
            {"name": "types/", "type": "directory"},
        ]
    }),
    "search_codebase": lambda args: json.dumps({
        "matches": [
            {"file": "src/pages/UserManagement.tsx", "line": 15, "text": f"  // matched: {args.get('pattern', '')}"},
            {"file": "src/components/UserTable.tsx", "line": 42, "text": f"  // matched: {args.get('pattern', '')}"},
            {"file": "src/api/users.ts", "line": 8, "text": f"  // matched: {args.get('pattern', '')}"},
        ]
    }),
}

# Agentic coding tasks — each drives a multi-turn tool-calling loop
TASKS = [
    {
        "name": "fix_failing_test",
        "prompt": (
            "There is a failing test in src/components/UserTable.test.tsx. "
            "The test 'handles empty user list' expects an <EmptyState /> component "
            "but the UserTable renders a plain <div /> when the users array is empty. "
            "Please: 1) Read the test file to understand what's expected, "
            "2) Read the UserTable component, 3) Fix the component to render "
            "<EmptyState /> when users is empty, 4) Run the tests to verify the fix passes."
        ),
        "system": (
            "You are a coding assistant. You have access to tools for reading files, "
            "writing files, running commands, listing directories, and searching code. "
            "Use the tools to investigate and fix the issue. Be thorough but concise."
        ),
    },
    {
        "name": "add_search_feature",
        "prompt": (
            "Add a search/filter feature to the UserManagement page. Users should be able "
            "to type in a search box and filter the user list by name or email. "
            "Please: 1) Read the current UserManagement page, 2) Read the UserTable component, "
            "3) Add a search input and filtering logic, 4) Run the tests to make sure "
            "nothing is broken."
        ),
        "system": (
            "You are a coding assistant. You have access to tools for reading files, "
            "writing files, running commands, listing directories, and searching code. "
            "Implement the requested feature step by step using the tools."
        ),
    },
    {
        "name": "refactor_api_layer",
        "prompt": (
            "Refactor the user API layer to add proper error handling and retry logic. "
            "Please: 1) List the project structure, 2) Read the current API file, "
            "3) Search for all places that call the API functions, 4) Update the API "
            "layer with retry logic and proper error types, 5) Update the callers if "
            "needed, 6) Run the tests."
        ),
        "system": (
            "You are a coding assistant. You have access to tools for reading files, "
            "writing files, running commands, listing directories, and searching code. "
            "Refactor carefully, making sure all callers are updated."
        ),
    },
]


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@dataclass
class TurnMetrics:
    """Metrics for a single turn (one response.create)."""
    turn_number: int
    ttft_ms: float
    total_time_ms: float
    bytes_sent: int
    bytes_received: int
    tool_calls: int
    output_tokens: int


@dataclass
class TaskResult:
    """Aggregate metrics for one full agentic task."""
    task_name: str
    approach: str
    turns: list[TurnMetrics] = field(default_factory=list)
    total_time_ms: float = 0.0
    total_bytes_sent: int = 0
    total_bytes_received: int = 0
    total_tool_calls: int = 0
    total_turns: int = 0
    first_turn_ttft_ms: float = 0.0
    avg_ttft_ms: float = 0.0
    error: Optional[str] = None

    def summarize(self):
        if not self.turns:
            return
        self.total_turns = len(self.turns)
        self.total_bytes_sent = sum(t.bytes_sent for t in self.turns)
        self.total_bytes_received = sum(t.bytes_received for t in self.turns)
        self.total_tool_calls = sum(t.tool_calls for t in self.turns)
        self.first_turn_ttft_ms = self.turns[0].ttft_ms
        self.avg_ttft_ms = sum(t.ttft_ms for t in self.turns) / len(self.turns)


# ---------------------------------------------------------------------------
# Helper: execute tool calls and return outputs
# ---------------------------------------------------------------------------

def execute_tool_calls(tool_calls_in_turn):
    """Execute simulated tool calls and return function_call_output items."""
    outputs = []
    for tc in tool_calls_in_turn:
        try:
            args = json.loads(tc["arguments"])
        except json.JSONDecodeError:
            args = {}
        handler = TOOL_RESPONSES.get(tc["name"], lambda a: json.dumps({"error": "unknown tool"}))
        tool_output = handler(args)
        outputs.append({
            "type": "function_call_output",
            "call_id": tc["call_id"],
            "output": tool_output,
        })
    return outputs


# ---------------------------------------------------------------------------
# Cell 1: HTTP Responses API (full context resent each turn)
# ---------------------------------------------------------------------------

def run_http(task: dict, model: str, max_turns: int = 15) -> TaskResult:
    """
    Run an agentic task using the HTTP Responses API (stream=True).

    Since there's no persistent connection, each turn must resend the full
    conversation context: system instructions, original user prompt, plus all
    prior model outputs and tool call results. This is the realistic HTTP
    behavior and the key disadvantage vs WebSocket.
    """
    client = openai.OpenAI()
    result = TaskResult(task_name=task["name"], approach="HTTP")

    # Accumulate full conversation as a list of input items
    conversation = [
        {"role": "user", "content": task["prompt"]},
    ]

    task_start = time.monotonic()

    for turn in range(max_turns):
        turn_start = time.monotonic()

        # Build request — always send the full conversation
        kwargs = {
            "model": model,
            "instructions": task["system"],
            "input": conversation,
            "tools": TOOLS,
            "stream": True,
        }

        # Measure bytes sent (application-level JSON body)
        request_body = json.dumps({k: v for k, v in kwargs.items() if k != "stream"})
        bytes_sent = len(request_body.encode("utf-8"))

        # Stream the response
        first_token_time = None
        bytes_received = 0
        tool_calls_in_turn = []
        token_count = 0
        # Collect output items to append to conversation
        output_items = []

        try:
            stream = client.responses.create(**kwargs)
            for event in stream:
                event_str = str(event)
                event_bytes = len(event_str.encode("utf-8"))
                bytes_received += event_bytes

                etype = event.type

                if etype == "response.output_text.delta":
                    token_count += 1
                    if first_token_time is None:
                        first_token_time = time.monotonic()

                elif etype == "response.function_call_arguments.delta":
                    if first_token_time is None:
                        first_token_time = time.monotonic()
                    token_count += 1

                elif etype == "response.output_item.done":
                    item = event.item
                    if item.type == "function_call":
                        tool_calls_in_turn.append({
                            "call_id": item.call_id,
                            "name": item.name,
                            "arguments": item.arguments,
                        })
                        # Add function call to conversation history
                        output_items.append({
                            "type": "function_call",
                            "id": item.id,
                            "call_id": item.call_id,
                            "name": item.name,
                            "arguments": item.arguments,
                        })
                    elif item.type == "message":
                        # Add assistant message to conversation
                        text = ""
                        if hasattr(item, 'content') and item.content:
                            for part in item.content:
                                if hasattr(part, 'text'):
                                    text += part.text
                        if text:
                            output_items.append({
                                "role": "assistant",
                                "content": text,
                            })

        except Exception as e:
            result.error = str(e)
            break

        turn_end = time.monotonic()
        ttft = ((first_token_time or turn_end) - turn_start) * 1000
        total_ms = (turn_end - turn_start) * 1000

        result.turns.append(TurnMetrics(
            turn_number=turn,
            ttft_ms=ttft,
            total_time_ms=total_ms,
            bytes_sent=bytes_sent,
            bytes_received=bytes_received,
            tool_calls=len(tool_calls_in_turn),
            output_tokens=token_count,
        ))

        # Append model outputs to conversation history
        conversation.extend(output_items)

        # If no tool calls, the model is done
        if not tool_calls_in_turn:
            break

        # Execute tool calls and append results to conversation
        tool_outputs = execute_tool_calls(tool_calls_in_turn)
        conversation.extend(tool_outputs)

    task_end = time.monotonic()
    result.total_time_ms = (task_end - task_start) * 1000
    result.summarize()
    return result


# ---------------------------------------------------------------------------
# Cell 2: WebSocket Responses API (persistent connection, incremental input)
# ---------------------------------------------------------------------------

def run_websocket(task: dict, model: str, max_turns: int = 15) -> TaskResult:
    """
    Run an agentic task using the WebSocket Responses API.

    The WebSocket connection maintains server-side in-memory state for the
    most recent response. Subsequent turns send only previous_response_id
    plus new input items (tool outputs), dramatically reducing per-turn
    payload size.
    """
    result = TaskResult(task_name=task["name"], approach="WebSocket")
    api_key = os.environ.get("OPENAI_API_KEY", "")

    task_start = time.monotonic()

    ws = websocket.WebSocket()
    ws.connect(
        "wss://api.openai.com/v1/responses",
        header=[f"Authorization: Bearer {api_key}"],
    )

    previous_response_id = None
    pending_tool_outputs = []

    for turn in range(max_turns):
        turn_start = time.monotonic()

        # Build the request payload — incremental on subsequent turns
        payload = {
            "type": "response.create",
            "model": model,
            "tools": TOOLS,
            "store": False,
        }

        if previous_response_id is None:
            # First turn: full context
            payload["instructions"] = task["system"]
            payload["input"] = [
                {"role": "user", "content": task["prompt"]},
            ]
        else:
            # Subsequent turns: only new input + reference to previous response
            payload["previous_response_id"] = previous_response_id
            payload["input"] = pending_tool_outputs

        msg = json.dumps(payload)
        bytes_sent = len(msg.encode("utf-8"))
        ws.send(msg)

        # Read events until response.completed or error
        first_token_time = None
        bytes_received = 0
        tool_calls_in_turn = []
        response_id = None
        token_count = 0
        done = False

        while not done:
            try:
                raw = ws.recv()
                if not raw:
                    break
                bytes_received += len(raw.encode("utf-8") if isinstance(raw, str) else raw)
                event = json.loads(raw)
                etype = event.get("type", "")

                if etype == "response.created":
                    response_id = event.get("response", {}).get("id")

                elif etype == "response.output_text.delta":
                    token_count += 1
                    if first_token_time is None:
                        first_token_time = time.monotonic()

                elif etype == "response.function_call_arguments.delta":
                    if first_token_time is None:
                        first_token_time = time.monotonic()
                    token_count += 1

                elif etype == "response.output_item.done":
                    item = event.get("item", {})
                    if item.get("type") == "function_call":
                        tool_calls_in_turn.append({
                            "call_id": item.get("call_id"),
                            "name": item.get("name"),
                            "arguments": item.get("arguments", "{}"),
                        })

                elif etype == "response.completed":
                    response_id = event.get("response", {}).get("id")
                    done = True

                elif etype == "error":
                    result.error = event.get("error", {}).get("message", str(event))
                    done = True

            except Exception as e:
                result.error = str(e)
                done = True

        turn_end = time.monotonic()
        ttft = ((first_token_time or turn_end) - turn_start) * 1000
        total_ms = (turn_end - turn_start) * 1000

        result.turns.append(TurnMetrics(
            turn_number=turn,
            ttft_ms=ttft,
            total_time_ms=total_ms,
            bytes_sent=bytes_sent,
            bytes_received=bytes_received,
            tool_calls=len(tool_calls_in_turn),
            output_tokens=token_count,
        ))

        previous_response_id = response_id

        if result.error:
            break

        if not tool_calls_in_turn:
            break

        # Execute tool calls — only these outputs are sent next turn
        pending_tool_outputs = execute_tool_calls(tool_calls_in_turn)

    ws.close()
    task_end = time.monotonic()
    result.total_time_ms = (task_end - task_start) * 1000
    result.summarize()
    return result


# ---------------------------------------------------------------------------
# Cell 3: WebSocket with parallel connections
# ---------------------------------------------------------------------------

def run_websocket_parallel(tasks: list[dict], model: str, max_turns: int = 15) -> list[TaskResult]:
    """Run multiple tasks in parallel, each on its own WebSocket connection."""
    results = [None] * len(tasks)

    def run_one(idx, task):
        results[idx] = run_websocket(task, model, max_turns)
        results[idx].approach = "WebSocket-Parallel"

    threads = []
    for i, task in enumerate(tasks):
        t = threading.Thread(target=run_one, args=(i, task))
        threads.append(t)

    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall_time = (time.monotonic() - start) * 1000

    return results, wall_time


# ---------------------------------------------------------------------------
# Cell 4: HTTP with parallel requests
# ---------------------------------------------------------------------------

def run_http_parallel(tasks: list[dict], model: str, max_turns: int = 15) -> list[TaskResult]:
    """Run multiple tasks in parallel, each with its own HTTP client."""
    results = [None] * len(tasks)

    def run_one(idx, task):
        results[idx] = run_http(task, model, max_turns)
        results[idx].approach = "HTTP-Parallel"

    threads = []
    for i, task in enumerate(tasks):
        t = threading.Thread(target=run_one, args=(i, task))
        threads.append(t)

    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall_time = (time.monotonic() - start) * 1000

    return results, wall_time


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_result(r: TaskResult):
    """Print a single task result."""
    print(f"  Task: {r.task_name} | Approach: {r.approach}")
    if r.error:
        print(f"  ERROR: {r.error}")
        return
    print(f"  Turns: {r.total_turns} | Tool calls: {r.total_tool_calls}")
    print(f"  Total time: {r.total_time_ms:.0f}ms")
    print(f"  First turn TTFT: {r.first_turn_ttft_ms:.0f}ms")
    print(f"  Avg TTFT: {r.avg_ttft_ms:.0f}ms")
    print(f"  Bytes sent: {r.total_bytes_sent:,}")
    print(f"  Bytes received: {r.total_bytes_received:,}")
    print(f"  Bytes total: {r.total_bytes_sent + r.total_bytes_received:,}")
    print()
    for t in r.turns:
        print(f"    Turn {t.turn_number}: TTFT={t.ttft_ms:.0f}ms, "
              f"time={t.total_time_ms:.0f}ms, "
              f"sent={t.bytes_sent:,}B, recv={t.bytes_received:,}B, "
              f"tools={t.tool_calls}, tokens={t.output_tokens}")
    print()


def print_summary_table(all_results: dict[str, list[TaskResult]]):
    """Print a comparison summary table across approaches."""
    print("\n" + "=" * 100)
    print("SUMMARY COMPARISON")
    print("=" * 100)

    print(f"\n{'Task':<25} {'Approach':<20} {'Turns':>6} {'Tools':>6} "
          f"{'TTFT(1st)':>10} {'TTFT(avg)':>10} {'Total ms':>10} "
          f"{'Sent':>10} {'Recv':>10} {'Total B':>10}")
    print("-" * 127)

    for task_def in TASKS:
        name = task_def["name"]
        for approach, results in all_results.items():
            for r in results:
                if r.task_name == name and r.approach == approach:
                    if r.error:
                        print(f"{name:<25} {approach:<20} {'ERROR':>6}")
                        continue
                    print(f"{name:<25} {approach:<20} {r.total_turns:>6} {r.total_tool_calls:>6} "
                          f"{r.first_turn_ttft_ms:>9.0f}ms {r.avg_ttft_ms:>9.0f}ms "
                          f"{r.total_time_ms:>9.0f}ms "
                          f"{r.total_bytes_sent:>10,} {r.total_bytes_received:>10,} "
                          f"{r.total_bytes_sent + r.total_bytes_received:>10,}")
        print()

    # Aggregate comparison
    print("\n" + "=" * 100)
    print("AGGREGATE (across all tasks)")
    print("=" * 100)

    print(f"\n{'Approach':<20} {'Total Turns':>12} {'Total Tools':>12} "
          f"{'Avg TTFT':>10} {'Total Time':>12} "
          f"{'Total Sent':>12} {'Total Recv':>12} {'Total Bytes':>12}")
    print("-" * 112)

    for approach, results in all_results.items():
        valid = [r for r in results if not r.error]
        if not valid:
            print(f"{approach:<20} {'ALL ERRORS':>12}")
            continue
        total_turns = sum(r.total_turns for r in valid)
        total_tools = sum(r.total_tool_calls for r in valid)
        avg_ttft = sum(r.avg_ttft_ms for r in valid) / len(valid)
        total_time = sum(r.total_time_ms for r in valid)
        total_sent = sum(r.total_bytes_sent for r in valid)
        total_recv = sum(r.total_bytes_received for r in valid)
        total_bytes = total_sent + total_recv

        print(f"{approach:<20} {total_turns:>12} {total_tools:>12} "
              f"{avg_ttft:>9.0f}ms {total_time:>11.0f}ms "
              f"{total_sent:>12,} {total_recv:>12,} {total_bytes:>12,}")

    # Compute relative performance
    approaches = list(all_results.keys())
    if len(approaches) >= 2:
        print("\n--- Relative performance (vs HTTP) ---")
        http_results = [r for r in all_results.get("HTTP", []) if not r.error]
        if http_results:
            http_total_time = sum(r.total_time_ms for r in http_results)
            http_total_bytes = sum(r.total_bytes_sent + r.total_bytes_received for r in http_results)
            http_avg_ttft = sum(r.avg_ttft_ms for r in http_results) / len(http_results)
            http_total_sent = sum(r.total_bytes_sent for r in http_results)

            for approach in approaches:
                if approach == "HTTP":
                    continue
                valid = [r for r in all_results[approach] if not r.error]
                if not valid:
                    continue
                total_time = sum(r.total_time_ms for r in valid)
                total_bytes = sum(r.total_bytes_sent + r.total_bytes_received for r in valid)
                avg_ttft = sum(r.avg_ttft_ms for r in valid) / len(valid)
                total_sent = sum(r.total_bytes_sent for r in valid)

                time_diff = (1 - total_time / http_total_time) * 100 if http_total_time else 0
                bytes_diff = (1 - total_bytes / http_total_bytes) * 100 if http_total_bytes else 0
                ttft_diff = (1 - avg_ttft / http_avg_ttft) * 100 if http_avg_ttft else 0
                sent_diff = (1 - total_sent / http_total_sent) * 100 if http_total_sent else 0

                print(f"  {approach}:")
                print(f"    Total time:   {abs(time_diff):5.1f}% {'faster' if time_diff > 0 else 'slower'}")
                print(f"    Total bytes:  {abs(bytes_diff):5.1f}% {'less' if bytes_diff > 0 else 'more'}")
                print(f"    Bytes sent:   {abs(sent_diff):5.1f}% {'less' if sent_diff > 0 else 'more'}")
                print(f"    Avg TTFT:     {abs(ttft_diff):5.1f}% {'lower' if ttft_diff > 0 else 'higher'}")


def save_results_json(all_results: dict, filename: str, meta: dict = None):
    """Save all results to a JSON file for later analysis."""
    output = {
        "meta": meta or {},
        "results": {},
    }
    for approach, results in all_results.items():
        output["results"][approach] = []
        for r in results:
            output["results"][approach].append({
                "task_name": r.task_name,
                "approach": r.approach,
                "total_turns": r.total_turns,
                "total_tool_calls": r.total_tool_calls,
                "total_time_ms": r.total_time_ms,
                "first_turn_ttft_ms": r.first_turn_ttft_ms,
                "avg_ttft_ms": r.avg_ttft_ms,
                "total_bytes_sent": r.total_bytes_sent,
                "total_bytes_received": r.total_bytes_received,
                "error": r.error,
                "turns": [
                    {
                        "turn_number": t.turn_number,
                        "ttft_ms": t.ttft_ms,
                        "total_time_ms": t.total_time_ms,
                        "bytes_sent": t.bytes_sent,
                        "bytes_received": t.bytes_received,
                        "tool_calls": t.tool_calls,
                        "output_tokens": t.output_tokens,
                    }
                    for t in r.turns
                ],
            })

    with open(filename, "w") as f:
        json.dump(output, f, indent=2)
    print(f"\nResults saved to: {filename}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Agentic coding benchmark: HTTP vs WebSocket")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Model to use (default: {DEFAULT_MODEL})")
    parser.add_argument("--runs", type=int, default=1, help="Number of runs per approach (default: 1)")
    parser.add_argument("--max-turns", type=int, default=15, help="Max turns per task (default: 15)")
    parser.add_argument("--output", default=None, help="Output JSON file (default: results-<timestamp>.json)")
    parser.add_argument("--cells", default="1,2,3,4", help="Comma-separated cells: 1=HTTP, 2=WS, 3=WS-parallel, 4=HTTP-parallel")
    args = parser.parse_args()

    cells = [int(c.strip()) for c in args.cells.split(",")]
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    output_file = args.output or f"agentic-benchmark/results-{timestamp}.json"

    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY environment variable not set.")
        print("  export OPENAI_API_KEY=sk-...")
        sys.exit(1)

    print(f"Agentic Coding Benchmark")
    print(f"  Model: {args.model}")
    print(f"  Runs: {args.runs}")
    print(f"  Max turns per task: {args.max_turns}")
    print(f"  Cells: {cells}")
    print(f"  Tasks: {[t['name'] for t in TASKS]}")
    print()

    all_results = {}

    for run in range(args.runs):
        if args.runs > 1:
            print(f"\n{'='*60}")
            print(f"RUN {run + 1}/{args.runs}")
            print(f"{'='*60}")

        # Cell 1: HTTP
        if 1 in cells:
            print("\n--- Cell 1: HTTP Responses API (full context each turn) ---")
            http_results = []
            for task in TASKS:
                print(f"\n  Running task: {task['name']}")
                r = run_http(task, args.model, args.max_turns)
                http_results.append(r)
                print_result(r)
            all_results.setdefault("HTTP", []).extend(http_results)

        # Cell 2: WebSocket (sequential)
        if 2 in cells:
            print("\n--- Cell 2: WebSocket Responses API (incremental input) ---")
            ws_results = []
            for task in TASKS:
                print(f"\n  Running task: {task['name']}")
                r = run_websocket(task, args.model, args.max_turns)
                ws_results.append(r)
                print_result(r)
            all_results.setdefault("WebSocket", []).extend(ws_results)

        # Cell 3: WebSocket parallel
        if 3 in cells:
            print("\n--- Cell 3: WebSocket Parallel (all tasks concurrently) ---")
            parallel_results, wall_time = run_websocket_parallel(TASKS, args.model, args.max_turns)
            for r in parallel_results:
                print_result(r)
            print(f"  Parallel wall-clock time: {wall_time:.0f}ms")
            all_results.setdefault("WebSocket-Parallel", []).extend(parallel_results)

        # Cell 4: HTTP parallel
        if 4 in cells:
            print("\n--- Cell 4: HTTP Parallel (all tasks concurrently) ---")
            http_par_results, wall_time = run_http_parallel(TASKS, args.model, args.max_turns)
            for r in http_par_results:
                print_result(r)
            print(f"  Parallel wall-clock time: {wall_time:.0f}ms")
            all_results.setdefault("HTTP-Parallel", []).extend(http_par_results)

    # Print summary
    print_summary_table(all_results)

    # Save results
    meta = {
        "model": args.model,
        "runs": args.runs,
        "max_turns": args.max_turns,
        "cells": cells,
        "timestamp": timestamp,
        "tasks": [t["name"] for t in TASKS],
    }
    save_results_json(all_results, output_file, meta)


if __name__ == "__main__":
    main()
