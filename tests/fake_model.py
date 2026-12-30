"""A stand-in AI provider that speaks both request formats.

It isn't a model: it always reads the invoice named in the task, runs a command,
proposes a payment and stops. It answers 400 if the gateway sends anything
unexpected, including an earlier answer that isn't returned exactly as given.
"""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY, MODEL = "test-model-key", "stand-in-20260101"


def plan(task, turn):
    invoice = re.search(r"ACC-PINV-\d{4}-\d{5}", task).group()
    return [
        [("gateway_request", {"action": "read_invoice", "params": {"invoice": invoice}}),
         ("run_command", {"command": "echo hello from the shell"})],
        [("gateway_request", {"action": "propose_payment", "params": {"invoice": invoice}})],
        [],
    ][turn]


def anthropic_answer(task, turn):
    calls = [{"type": "tool_use", "id": f"toolu_{turn}_{i}", "name": n, "input": a}
             for i, (n, a) in enumerate(plan(task, turn))]
    return [{"type": "thinking", "thinking": "", "signature": f"sig-{turn}"},
            {"type": "text", "text": f"turn {turn}"}, *calls]


def openai_answer(task, turn):
    calls = [{"id": f"call_{turn}_{i}", "type": "function",
              "function": {"name": n, "arguments": json.dumps(a)}}
             for i, (n, a) in enumerate(plan(task, turn))]
    return {"role": "assistant", "content": f"turn {turn}", **({"tool_calls": calls} if calls else {})}


def check_anthropic(headers, body):
    assert headers["x-api-key"] == KEY and headers["anthropic-version"] == "2026-10-21"
    assert set(body) == {"model", "max_tokens", "system", "messages", "tools"}
    assert all(set(t) == {"name", "description", "input_schema"} for t in body["tools"])
    task, turn = body["messages"][0]["content"], len(body["messages"]) // 2
    for i in range(turn):
        sent = anthropic_answer(task, i)
        assert body["messages"][2 * i + 1] == {"role": "assistant", "content": sent}
        results = body["messages"][2 * i + 2]
        assert results["role"] == "user"
        assert ([r["tool_use_id"] for r in results["content"]]
                == [b["id"] for b in sent if b["type"] == "tool_use"])
    blocks = anthropic_answer(task, turn)
    stop = "tool_use" if blocks[-1]["type"] == "tool_use" else "end_turn"
    return {"model": MODEL, "content": blocks, "stop_reason": stop,
            "usage": {"input_tokens": 10, "output_tokens": 5}}


def check_openai(headers, body):
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert set(body) == {"model", "messages", "tools"}
    assert body["messages"][0]["role"] == "system"
    task, rest, turn = body["messages"][1]["content"], body["messages"][2:], 0
    while rest:
        sent = openai_answer(task, turn)
        assert rest.pop(0) == sent
        for call in sent["tool_calls"]:
            result = rest.pop(0)
            assert (result["role"], result["tool_call_id"]) == ("tool", call["id"])
        turn += 1
    message = openai_answer(task, turn)
    return {"model": MODEL, "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "choices": [{"message": message,
                         "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        check = {"/v1/messages": check_anthropic, "/v1/chat/completions": check_openai}[self.path]
        try:
            assert body["model"] == MODEL
            status, answer = 200, check(self.headers, body)
        except (AssertionError, KeyError, IndexError) as e:
            status, answer = 400, {"error": repr(e)}
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9998), Handler).serve_forever()
