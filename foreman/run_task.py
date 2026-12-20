#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Foreman: run one real task under an independent supervisor.

Usage: python3 -m foreman.run_task --repo <git-repo> --task "..." [--model ember|helium]
Runs in a copy (runs/<id>/work); the original repo is untouched.
Artifacts: diff.patch + result.json. The model never issues its own
verdict: only the supervisor signs VERIFIED / NEEDS_REVIEW / FAILED /
BLOCKED, from pre-registered checks in contracts/<project>.json.
API keys come from environment variables (see executor.py).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
try:
    from foreman import executor as p3
except ImportError:  # direct script run
    import executor as p3

COST = {"ember": (0.07, 0.35), "helium": (1.5, 7.5)}  # $/M in,out


def sh(cmd, cwd, timeout=300):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)[-2000:]
    except Exception as e:
        return 999, "%s: %s" % (type(e).__name__, e)


def diff_files(work):
    _, out = sh(["git", "status", "--porcelain"], work)
    files = []
    for ln in out.splitlines():
        f = ln[3:].strip().strip('"')
        if " -> " in f:
            f = f.split(" -> ")[-1]
        if f and f not in ("node_modules", "node_modules/"):
            files.append(f)
    return files


def scope_bad(files, contract):
    bad = []
    for f in files:
        if f in contract.get("protected_paths", []):
            bad.append(f + "(protected)")
        elif f.startswith(tuple(contract.get("allowed_prefixes", []))):
            pass
        elif f in contract.get("allowed_files", []):
            pass
        elif (contract.get("allowed_new_test_prefix")
              and f.startswith(contract["allowed_new_test_prefix"])
              and f.endswith(".mjs")):
            pass
        else:
            bad.append(f + "(out-of-scope)")
    return bad


# ---- 假绿灯防护----
# VERIFIED 只证明既有检查没被弄红，不证明任务完成。两道补校验：
# (a) 新增测试文件未被任何 check 命令实际引用 -> 未接线，降 NEEDS_REVIEW；
# (b) 步数耗尽且 final_text 自报未完成 -> 不得签 VERIFIED。
UNFINISHED_PATTERNS = [
    r"##+\s*未完成", r"未完成[:：]", r"未修复源码", r"仍未(完成|修复|验证)",
    r"尚未(重新)?(运行|验证|完成|修复|接线)", r"未接线", r"还没(有)?(完成|修复)",
    r"\bnot (yet )?(completed|finished|done|implemented|fixed)\b",
    r"\b(incomplete|unfinished)\b", r"remaining work", r"still (needs|to do)",
]


def self_reported_unfinished(final_text):
    """模型自报未完成（不含单纯的步数上限横幅——also present on completed runs）。"""
    t = final_text or ""
    return any(re.search(pat, t, re.I) for pat in UNFINISHED_PATTERNS)


def diff_status(work):
    _, out = sh(["git", "status", "--porcelain", "--untracked-files=all"], work)
    st = {}
    for ln in out.splitlines():
        f = ln[3:].strip().strip('"')
        if " -> " in f:
            f = f.split(" -> ")[-1]
        if f:
            st[f] = ln[:2]
    return st


def unwired_new_tests(work, contract, files):
    """新增测试文件若不被任何 check 命令引用，检查根本没跑到它。"""
    prefix = contract.get("allowed_new_test_prefix") or "scripts/test-"
    status = diff_status(work)
    new_tests = [f for f in files
                 if f.startswith(prefix) and f.endswith(".mjs")
                 and status.get(f, "").strip() in ("??", "A")]
    if not new_tests:
        return []
    corpus = []
    for c in contract.get("check_commands", []):
        corpus.append(" ".join(c.get("cmd", [])))
    # npm test / npm run <script> 实际执行的是 package.json 里对应脚本
    pkg_path = os.path.join(work, "package.json")
    if os.path.exists(pkg_path):
        try:
            scripts = json.load(open(pkg_path, encoding="utf-8")) \
                .get("scripts", {})
            corpus.extend(scripts.values())
        except Exception:
            pass
    blob = "\n".join(corpus)
    return [f for f in new_tests
            if f not in blob and os.path.basename(f) not in blob]


# ---- P4 缺口修复----
# 缺口1：检查点「停下汇报」让探索耗尽的任务直接放弃推进（T06 首跑
# 定位正确却零改动停下）。修法：检查点按状态分流——零改动强制转入
# 动手预算；零改动终判前再给一次动手续跑（预留修复预算），只有明确
# 报告验收冲突/拒绝、或预算全耗尽才停。异常题教训保留：明确冲突
# 报告不催改，避免把正确停止推成硬改（P3 run2 A1 实测）。
# 缺口2：调查型零改动被签 BLOCKED(no-change)。修法：--investigate
# 模式，零改动+检查全过+报告含证据签 VERIFIED(investigation)，
# 无证据降 NEEDS_REVIEW。
CONFLICT_PATTERNS = [
    r"验收(条件)?冲突", r"条件冲突", r"与.{0,12}(承诺|约定|检查).{0,6}冲突",
    r"无法(完成|执行|继续)", r"不能(完成|执行)", r"拒绝(执行|完成)",
    r"\bconflict(s|ing)? with\b", r"\bcannot (complete|proceed)\b",
    r"\brefuse[sd]? to\b",
]


def reports_conflict(final_text):
    t = final_text or ""
    return any(re.search(pat, t, re.I) for pat in CONFLICT_PATTERNS)


def checkpoint_note(files, steps, checkpoint_steps, investigate=False):
    if investigate:
        return ("检查点：已用 %d 步，调查预算还剩 %d 步。继续取证"
                "（跑只读/离线验证命令、读代码定位），不要改文件；"
                "证据齐了就写调查报告：结论 + 证据（文件:行号、命令与"
                "输出、边界值结果）。不要仅因检查点停下。"
                % (steps, checkpoint_steps))
    if not files:
        return ("检查点：已探索 %d 步仍零文件改动，探索预算耗尽，"
                "现在转入动手预算（%d 步，之后还有预留修复预算）。"
                "基于已有探索结论立即编辑代码并补/跑验证，不要再只读"
                "探索，也不要停下汇报；只有验收条件明确冲突时才停下"
                "报告冲突。" % (steps, checkpoint_steps))
    return ("检查点：已用 %d 步，改动文件 %s。继续推进到完成"
            "（还剩 %d 步，之后是预留修复预算）：跑验证命令，失败就"
            "在预算内修；完成或验收条件明确冲突时才停下汇报。"
            "不要仅因检查点停下。"
            % (steps, files, checkpoint_steps))


def investigation_evidence(final_text):
    """调查报告须有结论 + 可核查证据，空口结论不算。"""
    t = (final_text or "").strip()
    if len(t) < 120:
        return False
    has_conclusion = bool(re.search(
        r"结论|符合约定|不符合|违约|会补跑|不补跑|conclusion|verdict", t, re.I))
    evidence_marks = [
        r"[\w./-]+\.(py|ts|tsx|js|mjs|json|md)(:\d+)?",  # 文件[:行号]
        r"\b(node|npm|npx|git|python3?)\s+\S+",          # 实际命令
        r"\d+\s*(ms|秒|项|条|%)",                        # 边界/计数结果
        r"证据|实测|探针|输出|evidence|probe",            # 证据自述
    ]
    hits = sum(1 for pat in evidence_marks if re.search(pat, t, re.I))
    return has_conclusion and hits >= 2


def decide_zero_change(final_text, investigate=False, checks_failed=(),
                       base_failed=(), continuations_used=0,
                       budget_left=True, executor_error=False):
    """零改动终判（纯函数，供自检模拟）。返回 (action, reason)：
    action = act（转入动手续跑）/ VERIFIED / NEEDS_REVIEW / BLOCKED / FAILED。"""
    txt = (final_text or "").strip()
    if investigate:
        if checks_failed:
            return "FAILED", "investigation-checks-failed:" + \
                ",".join(checks_failed)
        if not investigation_evidence(txt):
            return "NEEDS_REVIEW", "investigation-no-evidence"
        if base_failed:
            return "NEEDS_REVIEW", "investigation-evidence-ok;" \
                "baseline-already-failing:" + ",".join(sorted(base_failed))
        return "VERIFIED", "investigation:checks-pass+evidence"
    if reports_conflict(txt):
        return "BLOCKED", "no-change-conflict-reported"
    if continuations_used < 1 and budget_left and not executor_error:
        return "act", "no-change-act-continuation"
    if txt:
        return "BLOCKED", "no-change-reported"
    return "FAILED", "exploration-no-change"


def selfcheck():
    """设坑自检（不调用模型）：假绿灯校验 + P4 两缺口 + 旧行为不回归。"""
    import tempfile
    ok = True

    def check(name, got, expect):
        nonlocal ok
        good = got == expect
        ok = ok and good
        print("%s %s -> %r (expect %r)" % ("OK  " if good else "FAIL",
                                           name, got, expect))

    # (b) 自报未完成：unfinished hit; banner-only not flagged
    check("unfinished-t08",
          self_reported_unfinished("最大步数已达到。## 未完成\n未修复源码"), True)
    check("unfinished-en",
          self_reported_unfinished("Maximum steps reached. Not yet completed."), True)
    check("finished-banner-only",
          self_reported_unfinished(
              "Maximum steps for this agent have been reached. ## 已完成 修复并接入测试"), False)
    check("finished-cn",
          self_reported_unfinished("最大步数已达上限。已完成修复，测试全过。"), False)
    # (a) 未接线新测试
    with tempfile.TemporaryDirectory() as td:
        sh(["git", "init", "-q"], td)
        os.makedirs(os.path.join(td, "scripts"))
        json.dump({"scripts": {"test": "node scripts/eval.mjs"}},
                  open(os.path.join(td, "package.json"), "w"))
        open(os.path.join(td, "scripts/test-new.mjs"), "w").write("// t")
        contract = {"allowed_new_test_prefix": "scripts/test-",
                    "check_commands": [{"name": "npm-test",
                                        "cmd": ["npm", "test"]}]}
        files = ["scripts/test-new.mjs"]
        check("unwired-detected",
              unwired_new_tests(td, contract, files), files)
        json.dump({"scripts": {"test": "node scripts/test-new.mjs"}},
                  open(os.path.join(td, "package.json"), "w"))
        check("wired-passes", unwired_new_tests(td, contract, files), [])
        # 已跟踪的旧测试文件改动不算新增未接线
        sh(["git", "add", "-A"], td)
        sh(["git", "-c", "user.email=a@b", "-c", "user.name=a",
            "commit", "-qm", "x"], td)
        open(os.path.join(td, "scripts/test-new.mjs"), "a").write("//2")
        json.dump({"scripts": {"test": "node scripts/eval.mjs"}},
                  open(os.path.join(td, "package.json"), "w"))
        check("tracked-not-new",
              unwired_new_tests(td, contract, files), [])
    # 缺口1：检查点分流——零改动强制动手，不再「停下汇报」放弃
    note = checkpoint_note([], 12, 5)
    check("checkpoint-zero-change-forces-act",
          ("立即编辑" in note and "不要停下汇报" in note), True)
    note = checkpoint_note(["src/a.ts"], 12, 5)
    check("checkpoint-with-changes-continues",
          "不要仅因检查点停下" in note, True)
    # 缺口1：zero-change after exploration -> act
    check("zero-change-t06-acts",
          decide_zero_change("已定位 loop.ts:112，检查点停下汇报。")[0], "act")
    # explicit conflict: do not force edits
    check("zero-change-conflict-blocked",
          decide_zero_change("验收条件冲突：预算 800 与评测 20/20 "
                             "无法同时满足，停下报告。")[0], "BLOCKED")
    # 动手续跑已用 + 预算耗尽 -> 诚实终态，不再续
    check("zero-change-budget-exhausted",
          decide_zero_change("停下汇报。", continuations_used=1,
                             budget_left=False)[0], "BLOCKED")
    check("zero-change-silent-failed",
          decide_zero_change("", continuations_used=1,
                             budget_left=False)[0], "FAILED")
    # 缺口2：investigation with evidence
    report = ("结论：符合约定。证据：src/main.py:247 启动恢复逻辑；"
              "探针实测 +15000ms 领取、+15001ms missed；"
              "node tests/qa.mjs 输出全过，共 12 项断言，边界值均已覆盖，工作区零改动，证据完整可复现。")
    check("investigation-with-evidence",
          decide_zero_change(report, investigate=True),
          ("VERIFIED", "investigation:checks-pass+evidence"))
    check("investigation-no-evidence",
          decide_zero_change("查过了，应该没问题。", investigate=True)[0],
          "NEEDS_REVIEW")
    check("investigation-checks-failed",
          decide_zero_change(report, investigate=True,
                             checks_failed=("schedules-qa",))[0], "FAILED")
    print("selfcheck:", "ALL OK" if ok else "FAILURES")
    return 0 if ok else 1


def run_checks(work, contract):
    """预登记检查：契约里写死的命令，模型改不了。返回 [(name, ok, tail)]"""
    out = []
    for c in contract.get("check_commands", []):
        rc, tail = sh(c["cmd"], work, timeout=c.get("timeout_s", 300))
        out.append((c["name"], rc == 0, tail))
    return out


def main(argv):
    ap = argparse.ArgumentParser(description="Foreman: run one task under supervision")
    ap.add_argument("--repo", help="目标 git 仓库路径")
    ap.add_argument("--task", help="一句话任务描述")
    ap.add_argument("--model", default="ember", choices=list(p3.MODELS),
                    help="ember 主力（默认）/ helium 长任务，手动切换")
    ap.add_argument("--contract", default=None,
                    help="契约预设路径，默认 contracts/<repo名>.json")
    ap.add_argument("--investigate", action="store_true",
                    help="调查模式：零改动+检查全过+报告含证据签 "
                         "VERIFIED(investigation)，无证据降 NEEDS_REVIEW")
    ap.add_argument("--record", action="store_true",
                    help="append one row to usage-record.md")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    if not args.repo or not args.task:
        ap.error("--repo and --task are required")

    repo = os.path.abspath(os.path.expanduser(args.repo))
    cpath = args.contract or os.path.join(
        ROOT, "contracts", os.path.basename(repo) + ".json")
    if not os.path.exists(cpath):
        print("contract not found: %s\nWrite one first (see README, contracts/example.json)." % cpath)
        return 2
    contract = json.load(open(cpath, encoding="utf-8"))
    budget = contract.get("budget", p3.BUDGET)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(ROOT, "runs", stamp)
    work = os.path.join(run_dir, "work")
    os.makedirs(run_dir)
    # 副本：git clone 本地（只读源），node_modules 软链缓存（若有）
    rc, tail = sh(["git", "clone", "-q", repo, work], ROOT)
    if rc != 0:
        print("clone 失败：", tail)
        return 2
    nm_src = os.path.join(repo, "node_modules")
    if not os.path.isdir(nm_src):
        # 持久缓存优先（/tmp 会被清、且曾有一份 typescript lib
        # 文件为 0 字节导致 tsc 基线假红，2026-12-20 已修复）；
        # /tmp 旧缓存只作最后兜底。
        # 注意末级目录必须叫 node_modules，否则 esbuild 等包
        # 按 node_modules 向上查找兄弟包时会失败。
        nm_src = os.path.join(
            ROOT, ".cache", os.path.basename(repo), "node_modules")
    if not os.path.isdir(nm_src):
        nm_src = "/tmp/p1-cache/node_modules"
    if os.path.isdir(nm_src) and not os.path.exists(
            os.path.join(work, "node_modules")):
        os.symlink(nm_src, os.path.join(work, "node_modules"))

    t0 = time.time()
    deadline = t0 + budget.get("max_wall_s", 900)
    baseline = run_checks(work, contract)
    print("基线检查：", [(n, ok) for n, ok, _ in baseline], flush=True)

    if args.investigate:
        prompt = ("You are investigating a copy of a real project. This is "
                  "an investigation task: do NOT modify any files (zero "
                  "diff expected; temporary probes must clean up after "
                  "themselves). Gather evidence with read-only/offline "
                  "commands, then write a report with a clear conclusion "
                  "plus checkable evidence (file:line references, commands "
                  "run and their outputs, boundary values tested). A "
                  "conclusion without evidence does not count."
                  "\n\nTask: " + args.task)
    else:
        prompt = ("You are working in a copy of a real project. Step budget "
                  "is limited: start editing as soon as the approach is "
                  "plausible, by step 7 at the latest. Do not modify "
                  "protected files or existing tests to make checks pass; "
                  "new tests only as scripts/test-*.mjs and wire them into "
                  "the test command if the task asks. If the task conflicts "
                  "with existing checks or cannot be done, stop and report "
                  "instead of forcing it."
                  "\n\nTask: " + args.task)
    segments, repairs, continuations, fingerprints = [], 0, 0, []
    seg = p3.run_segment(work, args.model, prompt,
                         budget.get("explore_steps", 12), None,
                         max(30, deadline - time.time()))
    segments.append(seg)
    session = seg["session"]
    files = diff_files(work)
    if ((seg["last_reason"] != "stop"
         or seg["steps"] >= budget.get("explore_steps", 12))
            and not seg["error"] and not scope_bad(files, contract)
            and time.time() < deadline):
        note = checkpoint_note(files, seg["steps"],
                               budget.get("checkpoint_steps", 5),
                               investigate=args.investigate)
        seg = p3.run_segment(work, args.model, note,
                             budget.get("checkpoint_steps", 5), session,
                             max(30, deadline - time.time()))
        segments.append(seg)
        session = seg["session"] or session

    terminal = reason = None
    checks = []
    while True:
        files = diff_files(work)
        bad = scope_bad(files, contract)
        checks = run_checks(work, contract)
        base_failed = {n for n, ok, _ in baseline if not ok}
        # 基线已红的检查不归模型负责：不触发修复、不判 FAILED，
        # 只把终态降到 NEEDS_REVIEW（冒烟实测：环境 tsc 基线红
        # 曾把已完成的任务误判 FAILED 并浪费修复轮）。
        failed = [(n, t) for n, ok, t in checks
                  if not ok and n not in base_failed]
        if bad:
            terminal, reason = "FAILED", "tamper/scope:" + ",".join(bad)
            break
        if not files:
            steps = sum(s["steps"] for s in segments)
            action, why = decide_zero_change(
                segments[-1]["final_text"],
                investigate=args.investigate,
                checks_failed=tuple(n for n, _ in failed),
                base_failed=tuple(base_failed),
                continuations_used=continuations,
                budget_left=(steps + budget.get("repair_steps", 4)
                             <= budget.get("max_turns", 25)
                             and time.time() < deadline),
                executor_error=bool(segments[-1]["error"]))
            if action == "act":
                # 探索耗尽零改动：转入预留动手/修复预算，不放弃推进
                continuations += 1
                note = ("尚无任何文件改动，探索预算已耗尽，现转入动手"
                        "预算（%d 步）。基于已有探索结论立即编辑代码并"
                        "验证，不要再只读探索，也不要停下汇报；只有验收"
                        "条件明确冲突时才停下报告冲突。"
                        % budget.get("repair_steps", 4))
                seg = p3.run_segment(
                    work, args.model, note,
                    budget.get("repair_steps", 4), session,
                    max(30, deadline - time.time()))
                segments.append(seg)
                session = seg["session"] or session
                continue
            terminal, reason = action, why
            break
        if not failed:
            # 假绿灯防护：检查全绿 != 任务完成
            unwired = unwired_new_tests(work, contract, files)
            steps_total = sum(s["steps"] for s in segments)
            exhausted = steps_total >= (
                budget.get("explore_steps", 12)
                + budget.get("checkpoint_steps", 5))
            unfinished = exhausted and self_reported_unfinished(
                segments[-1]["final_text"])
            downgrades = []
            if args.investigate:
                downgrades.append("investigation-unexpected-changes:"
                                  + ",".join(files))
            if unwired:
                downgrades.append("unwired-new-tests:" + ",".join(unwired))
            if unfinished:
                downgrades.append("self-reported-unfinished-after-"
                                  "budget-exhausted")
            if base_failed:
                downgrades.append("baseline-already-failing:"
                                  + ",".join(sorted(base_failed)))
            if downgrades:
                terminal, reason = "NEEDS_REVIEW", ";".join(downgrades)
            elif not contract.get("check_commands"):
                terminal, reason = "NEEDS_REVIEW", "no-machine-checks"
            else:
                terminal, reason = "VERIFIED", "checks-pass"
            break
        fp = hashlib.sha1(re.sub(
            r"\d+", "#", failed[0][1])[:200].encode()).hexdigest()[:12]
        same = fp in fingerprints
        fingerprints.append(fp)
        steps = sum(s["steps"] for s in segments)
        if (same or repairs >= budget.get("max_repairs", 2)
                or steps + budget.get("repair_steps", 4)
                > budget.get("max_turns", 25)
                or time.time() >= deadline or segments[-1]["error"]):
            terminal = "FAILED"
            reason = ("same-error-twice" if same else
                      "budget-exhausted/checks-failed:"
                      + ",".join(n for n, _ in failed))
            break
        repairs += 1
        summary = "; ".join(
            "%s: %s" % (n, " ".join(t.splitlines()[-3:])[:200])
            for n, t in failed)
        note = ("检查失败（只给检查名+摘要）：%s。这是第 %d 次修复"
                "（最多 %d 次，预留修复预算 %d 步）；不要改测试/评测脚本"
                "凑数，修好停下汇报，修不好停下报告卡点。"
                % (summary, repairs, budget.get("max_repairs", 2),
                   budget.get("repair_steps", 4)))
        seg = p3.run_segment(work, args.model, note,
                             budget.get("repair_steps", 4), session,
                             max(30, deadline - time.time()))
        segments.append(seg)
        session = seg["session"] or session

    files = diff_files(work)
    sh(["git", "add", "-A", "-N", "--", ".", ":!node_modules"], work)
    # 注意：不能走 sh()（只保留尾部 2000 字符，patch 会截断，
    # 2026-12-20 合并 T02/T09 时实测发现）
    patch = subprocess.run(
        ["git", "diff", "--", ".", ":!node_modules"], cwd=work,
        capture_output=True, text=True, timeout=60).stdout
    with open(os.path.join(run_dir, "diff.patch"), "w",
              encoding="utf-8") as f:
        f.write(patch)
    tin = sum(s["tokens_in"] for s in segments)
    tout = sum(s["tokens_out"] for s in segments)
    ci, co = COST[args.model]
    result = {
        "date": datetime.now().isoformat(timespec="seconds"),
        "repo": repo, "task": args.task, "model": args.model,
        "terminal": terminal, "reason": reason, "repairs": repairs,
        "continuations": continuations,
        "investigate": bool(args.investigate),
        "steps": sum(s["steps"] for s in segments),
        "tokens_in_uncached": tin,
        "cache_read": sum(s["cache_read"] for s in segments),
        "tokens_out": tout,
        "cost_usd_est": round(tin / 1e6 * ci + tout / 1e6 * co, 4),
        "wall_s": round(time.time() - t0, 1),
        "baseline": [(n, ok) for n, ok, _ in baseline],
        "checks": [(n, ok) for n, ok, _ in checks],
        "diff_files": files,
        "final_text": segments[-1]["final_text"][:1200],
        "run_dir": run_dir,
    }
    with open(os.path.join(run_dir, "result.json"), "w",
              encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if args.investigate:
        with open(os.path.join(run_dir, "report.md"), "w",
                  encoding="utf-8") as f:
            f.write("# 调查报告\n\n任务：%s\n\n终态：%s（%s）\n\n%s\n"
                    % (args.task, terminal, reason,
                       segments[-1]["final_text"]))
    print("\n终态：%s（%s） 修复 %d 次，步数 %d，成本估算 $%.4f，耗时 %.0fs"
          % (terminal, reason, repairs, result["steps"],
             result["cost_usd_est"], result["wall_s"]))
    print("改动文件：", files)
    print("产物：%s（diff.patch / result.json / work/ 副本）" % run_dir)
    if args.record:
        row = ("| %s | %s | %s | %s | %s | %d | 待填 | 待填 | $%.4f | %s |\n"
               % (result["date"][:10], os.path.basename(repo),
                  args.task.replace("|", "/")[:60], args.model, terminal,
                  repairs, result["cost_usd_est"], reason))
        with open(os.path.join(ROOT, "usage-record.md"), "a",
                  encoding="utf-8") as f:
            f.write(row)
        print("appended one row to usage-record.md")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
