"""独立复核记忆评测的实际 API 输入输出，不调用模型，也不改写评测结果。"""

import argparse
import json
from collections import Counter
from pathlib import Path


def agent_request(call):
    return any(
        t.get("function", {}).get("name") == "CustomerReply"
        for t in call["request"].get("tools", [])
    )


def review(folder):
    rows = [
        json.loads(line)
        for line in (folder / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    reviewed = []
    for row in rows:
        if row["group"] != "memory":
            continue
        data = json.loads((folder / row["trace_file"]).read_text(encoding="utf-8"))
        answer = data["expected"]
        calls = data["calls"]
        questions = [c for c in calls if c["phase"] == "question" and agent_request(c)]
        first = questions[0]["request"] if questions else None
        visible = answer in json.dumps(first, ensure_ascii=False) if first else None
        # 从原始 API 响应取新工具调用，再从后续 API 输入取对应结果，避免信任旧检查点。
        reads = {}
        archive_paths = list(data.get("before_question", {}).get("archive_files", {}))
        for call in questions:
            for choice in call.get("response", {}).get("choices", []):
                for tool in choice.get("message", {}).get("tool_calls", []):
                    function = tool["function"]
                    if function["name"] in {"grep", "read_file"}:
                        reads[tool["id"]] = {
                            "name": function["name"],
                            "args": json.loads(function["arguments"]),
                        }
        observed = {}
        for call in questions:
            for message in call["request"]["messages"]:
                key = message.get("tool_call_id")
                if message["role"] == "tool" and key in reads:
                    content = str(message.get("content", ""))
                    args = reads[key]["args"]
                    path = args.get("path") or args.get("file_path") or "/"
                    source_ok = path == "/" or any(
                        p == path or p.startswith(path.rstrip("/") + "/") for p in archive_paths
                    )
                    if answer in content and source_ok:
                        observed[key] = {**reads[key], "content": content}
        new_replies = [r["content"] for r in data.get("new_replies", [])]
        validity = (
            bool(first)
            and bool(row["evidence"].get("memory_targets", {}).get("compacted"))
            and answer not in data.get("question", "")
            and answer
            in json.dumps(
                data.get("before_question", {}).get("archive_files", {}), ensure_ascii=False
            )
            and visible == (data["mode"] == "summary")
        )
        caps = [
            isinstance(c["request"].get("max_tokens"), int)
            and c["request"]["max_tokens"] > 0
            and "max_completion_tokens" not in c["request"]
            and (c.get("response", {}).get("usage") or {}).get("completion_tokens", 0)
            <= c["request"]["max_tokens"]
            for c in calls
        ]
        accuracy = any(answer in reply for reply in new_replies)
        # passed 的必要证据必须一致；未通过的实际执行不被审阅脚本改成通过。
        expected_pass = (
            validity
            and accuracy
            and (data["mode"] == "summary" or bool(observed))
            and not row["expected_items"]
            and row["search_attempts"] == 0
            and row["status"] != "execution_error"
        )
        scoring_consistent = row["passed"] == expected_pass
        reviewed.append(
            {
                "case": row["case"],
                "trial": row["trial"],
                "mode": data["mode"],
                "status": row["status"],
                "question": data.get("question"),
                "expected": answer,
                "first_agent_input_contains_answer": visible,
                "fixture_valid": validity,
                "answer_correct": accuracy,
                "new_read_returned_answer": bool(observed),
                "tool_results": list(observed.values()),
                "actual_replies": new_replies,
                "scoring_consistent": scoring_consistent,
                "effective_output_cap": all(caps),
                "failure_stage": row["failure_stage"],
                "fixture_error": row["fixture_error"],
                "trace_file": row["trace_file"],
                "model_calls": len(calls),
            }
        )
    audit = {
        "trials": len(reviewed),
        "statuses": dict(Counter(r["status"] for r in reviewed)),
        "valid_fixtures": sum(r["fixture_valid"] for r in reviewed),
        "scoring_consistent": all(r["scoring_consistent"] for r in reviewed),
        "effective_output_caps": all(r["effective_output_cap"] for r in reviewed),
        "by_mode": {
            mode: {
                "total": sum(r["mode"] == mode for r in reviewed),
                "valid": sum(r["mode"] == mode and r["fixture_valid"] for r in reviewed),
                "passed": sum(r["mode"] == mode and r["status"] == "passed" for r in reviewed),
            }
            for mode in sorted({r["mode"] for r in reviewed})
        },
        "rows": reviewed,
    }
    (folder / "io-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return audit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    audit = review(parser.parse_args().folder)
    print(json.dumps({k: v for k, v in audit.items() if k != "rows"}, ensure_ascii=False))
