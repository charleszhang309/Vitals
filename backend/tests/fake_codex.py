"""Scripted stdio peer. Assertions deliberately kill the child on protocol regressions."""
import json
import sys
import time
from uuid import uuid4


mode = sys.argv[1]
threads = {}
requests = {}
print("stderr-canary", file=sys.stderr, flush=True)


def send(**message):
    print(json.dumps(message), flush=True)


def event(method, **fields):
    send(method=method, params={**base, **fields})


def ask(method, **fields):
    key = "private-" + turn
    requests[key] = (tid, turn, prompt)
    send(id=key, method=method, params={**base, "itemId": "item", **fields})


def end(status="completed"):
    event("turn/completed", turn={"status": status, "id": turn})


def message(text, **extra):
    event("item/completed", item=dict(type="agentMessage", id="message", text=text, **extra))


def changes(text):
    return [{"path": "canary.py", "kind": {"type": "update"}, "diff": "-old\n+" + text}]


for line in sys.stdin:
    frame = json.loads(line)
    method = frame.get("method")
    p = frame.get("params", {})
    key = frame.get("id")
    tid = p.get("threadId")
    if method == "initialize":
        assert p["clientInfo"]["name"] == "vitals" and p["capabilities"]["experimentalApi"]
        send(id=key, result={})
    elif method == "initialized":
        continue
    elif method == "mcpServerStatus/list":
        send(id=key, result={"data": [{"tools": {"bad": {}} if mode == "mcp" or (
            mode == "thread_mcp" and tid) else {}}], "nextCursor": None})
    elif method == "thread/start":
        assert p["ephemeral"] is False and p["config"]["projects"][p["cwd"]]["trust_level"] == "untrusted"
        assert p["approvalPolicy"] == "on-request" and p["approvalsReviewer"] == "user"
        tid = str(uuid4())
        write = p["sandbox"] == "workspace-write"
        sandbox = {"type": "workspaceWrite" if write else "readOnly", "networkAccess": mode == "unsafe"}
        if write:
            sandbox.update(writableRoots=[p["cwd"]], excludeSlashTmp=True, excludeTmpdirEnvVar=True)
        threads[tid] = {"sandbox": sandbox, "cwd": p["cwd"], "n": 0}
        if mode == "missing_roots":
            p.pop("runtimeWorkspaceRoots")
        send(id=key, result={**p, "thread": {"id": tid}, "sandbox": sandbox})
    elif method == "turn/start":
        t = threads[tid]
        assert mode == "ok" and p["sandboxPolicy"] == t["sandbox"] and p["cwd"] == t["cwd"]
        assert p["approvalPolicy"] == "on-request" and p["approvalsReviewer"] == "user"
        t["n"] += 1
        turn = tid + "-" + str(t["n"])
        base = {"threadId": tid, "turnId": turn}
        if p["input"][0]["text"].startswith("slow"):
            time.sleep(.5)
        send(id=key, result={"turn": {"id": turn}})
        prompt = p["input"][0]["text"].split()[0]
        if t["n"] > 1:
            assert t["cleaned"]
        t.update(previous=t.get("prompt"), prompt=prompt, base=base, cleaned=False)
        event("unknown/notification")
        if prompt in ("async", "Blue", "edits", "edit-error", "edit-wait"):
            for value in ("intermediate", "after" if t["n"] == 1 else "before"):
                event("turn/diff/updated", diff="diff --git a/test.py b/test.py\n"
                      "index " + "a" * 40 + ".." + "b" * 40 + "\n--- a/test.py\n+++ b/test.py\n"
                      "@@ -1 +1 @@\n-" + ("before" if t["n"] == 1 else "after") + "\n+" + value + "\n")
        if prompt in ("edits", "edit-error", "edit-wait"):
            event("item/completed", item=dict(type="commandExecution", id="cmd", command="echo ok"))
            if prompt != "edit-wait":
                end("failed" if prompt == "edit-error" else "completed")
            continue
        if prompt == "settings":
            event("thread/settings/updated", threadSettings={**p, "approvalPolicy": "never"})
        elif prompt == "hang":
            time.sleep(30)
        elif prompt == "crash":
            sys.exit(1)
        elif prompt == "inherited":
            import subprocess
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"],
                             stdout=sys.stdout, creationflags=subprocess.CREATE_NO_WINDOW)
            sys.exit(1)
        elif prompt == "broken":
            print("bad-canary", flush=True)
        elif prompt in ("async", "async-final", "sleep", "queue", "two-ended", "late-ack", "late-end", "early-end"):
            message("question-canary", delivery="async", questions=[{"title": "Colour", "options": ["Blue", "Red"]}])
            if prompt in ("queue", "two-ended"):
                event("item/completed", item=dict(type="agentMessage", id="second", text="", delivery="async",
                                                  questions=[{"title": "Size"}]))
            if prompt == "queue":
                ask("item/commandExecution/requestApproval", kind="command", environmentId="local",
                    command="cmd-canary", cwd=p["cwd"])
            if prompt == "async-final":
                event("item/completed", item=dict(type="agentMessage", id="final", text="finished anyway"))
            if prompt in ("async", "async-final", "two-ended"):
                end()
            else:
                # Remain in this turn indefinitely until steered or interrupted.
                event("item/started", item=dict(type="dynamicToolCall", id="sleep", tool="clock.sleep"))
                event("item/completed", item=dict(type="agentMessage", id="waiting", text="still waiting"))
        elif prompt == "Blue":
            assert t["n"] == 2 and t["previous"] in ("async", "async-final", "early-end", "late-end", "two-ended")
            message("answered")
            end()
        elif prompt == "Large":
            assert t["n"] == 3 and t["previous"] == "Blue"
            message("both answered")
            end()
        elif prompt == "blocking":
            ask("item/tool/requestUserInput", questions=[{"header": "Colour", "question": "Which?", "id": "q",
                                                         "options": [{"label": "Red"}], "isOther": False}])
        elif prompt in ("file", "huge"):
            event("item/started", item=dict(type="fileChange", id="item", changes=changes("diff-canary")))
            ask("item/fileChange/requestApproval", grantRoot="folder")
            time.sleep(.25)
            event("item/fileChange/patchUpdated", itemId="item",
                  changes=changes("updated" if prompt == "file" else "文" * 90000))
        elif prompt == "unknown":
            ask("item/permissions/requestApproval")
        elif prompt == "lines":
            ask("item/commandExecution/requestApproval", kind="command", environmentId="local",
                command="echo\r\n\tline\nend\r\u202e\u200b", cwd=p["cwd"])
        elif prompt == "outside":
            assert t["sandbox"]["type"] == "workspaceWrite" and t["sandbox"]["writableRoots"] == [t["cwd"]]
            ask("item/commandExecution/requestApproval", kind="command", environmentId="local",
                command="write outside project", cwd=p["cwd"],
                additionalPermissions={"fileSystem": {"write": ["C:/outside"]}})
        elif prompt in ("command", "long", "expired"):
            ask("item/commandExecution/requestApproval", kind="command", environmentId="local", command="cmd-canary" +
                ("x" * 32768 if prompt == "long" else ""), cwd=p["cwd"],
                availableDecisions=["accept", {"acceptWithExecpolicyAmendment": {}}, "acceptForSession"],
                networkApprovalContext={"protocol": "https", "host": "net-canary"})
            if prompt == "expired":
                event("serverRequest/resolved", requestId="private-" + turn)
        elif prompt == "done":
            message("final-canary" + "x" * 25000)
            end()
    elif method == "turn/steer":
        assert set(p) == {"threadId", "expectedTurnId", "input"} and p["expectedTurnId"] == turn
        assert p["input"] == [{"type": "text", "text": "Large" if t.get("steered") else "Blue", "text_elements": []}]
        t["steered"] = t.get("steered", 0) + 1
        if prompt in ("early-end", "late-end"):
            if prompt == "early-end":
                end()
            send(id=key, error={"code": -32600, "message": "no active turn"})
            if prompt == "late-end":
                end()
        else:
            assert prompt in ("sleep", "late-ack", "queue")
            if prompt == "late-ack":
                end()
            send(id=key, result={"turnId": turn})
            if prompt == "sleep":
                message("steered")
                end()
    elif method == "turn/interrupt":
        base = threads[tid]["base"]
        turn = base["turnId"]
        assert p["turnId"] == turn
        send(id=key, result={})
        end("interrupted")
    elif method == "thread/backgroundTerminals/clean":
        threads[tid]["cleaned"] = True
        send(id=key, result={})
    elif method == "thread/backgroundTerminals/list":
        assert threads[tid]["cleaned"]
        send(id=key, result={"data": [{}] if threads[tid]["prompt"] == "unclean" else [], "nextCursor": None})
    elif method is None:
        tid, turn, prompt = requests.pop(key)
        if prompt == "queue":
            assert t["steered"] == 2
        base = threads[tid]["base"]
        if prompt == "unknown":
            assert "error" in frame
        elif prompt == "blocking":
            assert frame["result"] == {"answers": {"q": {"answers": ["Red"]}}}
        else:
            assert frame["result"]["decision"] in ("accept", "acceptForSession", "decline")
            if prompt in ("long", "huge"):
                assert frame["result"]["decision"] == "decline"
        message("final-canary")
        end()
    else:
        raise AssertionError
