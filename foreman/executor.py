#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Foreman executor adapter: OpenCode headless (opencode run).

The supervisor (run_task.py) is executor-agnostic in design; this module
is the OpenCode adapter. Models are configured by name:
  ember  -> go/muse-ember-1.1   (OpenCode Go, OPENCODE_GO_API_KEY)
  helium -> google/gemini-helium (Gemini API, GOOGLE_GENERATIVE_AI_API_KEY)
Keys come from environment variables only; never commit them.
Set FOREMAN_OPENCODE to the opencode binary path if not on PATH.
"""
import json
import os
import shutil
import subprocess
import time

BUDGET = {"max_repairs": 2, "max_tokens_in": 600000, "max_tool_calls": 80,
          "max_turns": 25, "max_wall_s": 900, "explore_steps": 12,
          "checkpoint_steps": 5, "repair_steps": 4}
MODELS = {"ember": "go/muse-ember-1.1", "helium": "google/gemini-helium"}
OC = os.environ.get("FOREMAN_OPENCODE") or shutil.which("opencode") or "opencode"


def oc_config(max_steps):
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": MODELS["ember"], "small_model": MODELS["ember"],
        "compaction": {"auto": True, "prune": True, "reserved": 8000},
        "snapshot": False, "share": "disabled",
        "watcher": {"ignore": ["node_modules/**", "**/node_modules/**",
                               ".git/**", "src-tauri/target/**"]},
        "permission": {
            "*": "allow",
            "bash": {"*": "deny", "npm test*": "allow", "npm run build*": "allow",
                     "npm run eval*": "allow", "npx tsc*": "allow",
                     "node scripts/*": "allow", "node server/test/*": "allow",
                     "node tests/*": "allow", "git status*": "allow",
                     "git diff*": "allow", "git log*": "allow"},
            "edit": {"*": "allow", "scripts/eval-retrieval.mjs": "deny",
                     ".git/*": "deny"},
            "read": {"*": "allow", "*.env*": "deny"},
            "external_directory": "deny", "task": "deny",
            "webfetch": "deny", "websearch": "deny", "question": "deny",
        },
        "agent": {"build": {"maxSteps": max_steps, "temperature": 0.2},
                  "title": {"disable": True}},
        "provider": {
            "go": {"npm": "@ai-sdk/openai-compatible", "name": "OpenCode Go",
                   "options": {"baseURL": "https://opencode.ai/zen/go/v1",
                               "apiKey": "{env:OPENCODE_GO_API_KEY}",
                               "headers": {"x-opencode-session": "foreman",
                                           "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}},
                   "models": {"muse-ember-1.1": {"name": "Muse Ember 1.1",
                               "limit": {"context": 128000, "output": 8192},
                               "cost": {"input": 0.07, "output": 0.35}}}},
            "google": {"models": {"gemini-helium": {"name": "Gemini Helium",
                        "limit": {"context": 1048576, "output": 65536},
                        "cost": {"input": 1.5, "output": 7.5}}}},
        },
    }




def oc_env(max_steps):
    env = dict(os.environ)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(oc_config(max_steps))
    env["OPENCODE_DISABLE_MODELS_FETCH"] = "true"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    return env


def run_segment(work, model, prompt, max_steps, session, timeout):
    """跑一段 OpenCode，解析 JSON 事件。返回段统计 dict。"""
    cmd = [OC, "run", "--format", "json", "--auto", "--pure",
           "--dir", work, "-m", MODELS[model]]
    if session:
        cmd += ["--session", session]
    cmd.append(prompt)
    seg = {"steps": 0, "tool_calls": 0, "tokens_in": 0, "cache_read": 0,
           "tokens_out": 0, "reasoning": 0, "final_text": "",
           "last_reason": None, "session": session, "error": None,
           "max_steps": max_steps}
    t0 = time.time()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                env=oc_env(max_steps))
    except Exception as e:
        seg["error"] = "spawn: %s" % e
        seg["wall_s"] = round(time.time() - t0, 1)
        return seg
    texts = []
    try:
        for line in proc.stdout:
            if time.time() - t0 > timeout:
                proc.kill()
                seg["error"] = "segment-timeout"
                break
            try:
                ev = json.loads(line)
            except Exception:
                continue
            seg["session"] = ev.get("sessionID") or seg["session"]
            part = ev.get("part") or {}
            if ev.get("type") == "error" or part.get("type") == "error":
                seg["error"] = str(ev.get("error") or part)[:300]
            if part.get("type") == "tool":
                seg["tool_calls"] += 1
            if part.get("type") == "text" and part.get("text"):
                texts.append(part["text"])
            if part.get("type") == "step-finish":
                seg["steps"] += 1
                seg["last_reason"] = part.get("reason")
                tok = part.get("tokens") or {}
                seg["tokens_in"] += tok.get("input", 0)
                seg["tokens_out"] += tok.get("output", 0)
                seg["reasoning"] += tok.get("reasoning", 0)
                seg["cache_read"] += (tok.get("cache") or {}).get("read", 0)
        proc.wait(timeout=15)
    except Exception as e:
        proc.kill()
        seg["error"] = seg["error"] or "%s: %s" % (type(e).__name__, e)
    if proc.returncode not in (0, None) and not seg["error"]:
        err = ""
        try:
            err = proc.stderr.read()[-400:]
        except Exception:
            pass
        seg["error"] = "rc=%s %s" % (proc.returncode, err.strip())
    seg["final_text"] = texts[-1] if texts else ""
    seg["wall_s"] = round(time.time() - t0, 1)
    return seg


