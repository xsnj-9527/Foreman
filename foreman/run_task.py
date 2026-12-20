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
# (a) 新增测试文件未被 check 命令或任一 package.json 脚本实际引用
#     -> 未接线，降 NEEDS_REVIEW（子目录 package.json 如
#     engine/package.json 的接线同样承认，路径按其所在目录解析；
#     echo 提及、指向不存在文件等假接线不算）；
# (b) 步数耗尽且 final_text 自报未完成 -> 原则上不得签 VERIFIED；
#     但检查全过 + 新测试已接线 + diff 有实质源码改动时，机器证据
#     压过自报，签 VERIFIED 并标注 self-report-mismatch（SSE 型：
#     修复属实却自报未完成）。源码未改或测试未接线仍降（T08 型）。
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


_RUNNERS = {"node", "nodejs", "bun", "deno", "tsx", "ts-node",
            "python", "python3", "jest", "vitest", "mocha"}


def _wired_paths_from_command(tokens, cur_dir):
    """一条命令实际执行到的文件路径（相对 work 根、已规范化）。

    只认 runner（node/npx/bun/...）的参数或直接执行的脚本路径；
    echo 提及、注释式提及不算接线。路径按 cur_dir 解析，
    ../tests/x.mjs 这类子目录 package.json 的相对引用可达。
    含通配符的 token 原样返回（调用方 fnmatch）。
    """
    import shlex
    if isinstance(tokens, str):
        try:
            tokens = shlex.split(tokens)
        except ValueError:
            tokens = tokens.split()
    tokens = [t.strip("\"'") for t in tokens if t.strip("\"'")]
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]  # 环境变量赋值前缀
    if not tokens:
        return []
    exe = os.path.basename(tokens[0])
    args = tokens[1:]
    if exe in ("npx", "pnpm", "yarn", "bunx"):
        # npx tsx tests/x.mjs / npx jest tests/x：跳过工具名本身
        args = args[1:] if args and "/" not in args[0] else args
    elif exe not in _RUNNERS and "--test" not in tokens:
        # 直接执行脚本（./scripts/test-x.mjs）才算，其余命令不算
        if "/" in tokens[0] and tokens[0].endswith(
                (".mjs", ".js", ".cjs", ".ts", ".sh")):
            args = tokens[:1]
        else:
            return []
    out = []
    for tok in args:
        if tok.startswith("-") or "://" in tok:
            continue
        if "/" not in tok and not tok.endswith(
                (".mjs", ".js", ".cjs", ".ts", ".tsx", ".py")):
            continue
        out.append(os.path.normpath(os.path.join(cur_dir, tok)))
    return out


def _wired_paths_from_script(script, cur_dir):
    """package.json 脚本字符串：按 &&/;/|| 分段，跟踪 cd 切换目录。"""
    out = []
    for seg in re.split(r"&&|\|\||;", script):
        seg = seg.strip()
        if not seg:
            continue
        m = re.match(r"cd\s+(\S+)$", seg)
        if m:
            cur_dir = os.path.normpath(os.path.join(cur_dir, m.group(1)))
            continue
        out.extend(_wired_paths_from_command(seg, cur_dir))
    return out


def unwired_new_tests(work, contract, files):
    """新增测试文件若不被实际执行的命令引用，检查根本没跑到它。

    接线来源：契约 check_commands + 任意层级 package.json 的
    scripts（根目录与 engine/ 等子目录都算，路径按 package.json
    所在目录解析）。假接线不算：echo 提及、脚本指向不存在的
    文件、相对路径解析后与新测试不是同一文件。
    """
    import fnmatch
    prefix = contract.get("allowed_new_test_prefix") or "scripts/test-"
    status = diff_status(work)
    new_tests = [f for f in files
                 if f.startswith(prefix) and f.endswith(".mjs")
                 and status.get(f, "").strip() in ("??", "A")]
    if not new_tests:
        return []
    wired = []
    for c in contract.get("check_commands", []):
        wired.extend(_wired_paths_from_command(c.get("cmd", []), "."))
    for root, dirs, names in os.walk(work):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
        if "package.json" not in names:
            continue
        pkg_dir = os.path.relpath(root, work)
        try:
            scripts = json.load(open(os.path.join(root, "package.json"),
                                     encoding="utf-8")).get("scripts", {})
        except Exception:
            continue
        for value in scripts.values():
            if isinstance(value, str):
                wired.extend(_wired_paths_from_script(value, pkg_dir))

    def is_wired(f):
        if not os.path.exists(os.path.join(work, f)):
            return False
        return any(w == f or ("*" in w and fnmatch.fnmatch(f, w))
                   for w in wired)

    return [f for f in new_tests if not is_wired(f)]


def _is_test_or_wiring(f, new_test_prefix=None):
    base = os.path.basename(f)
    if base == "package.json":
        return True
    if new_test_prefix and f.startswith(new_test_prefix):
        return True
    if f.startswith(("tests/", "test/", "scripts/test-")):
        return True
    if "/test/" in "/" + f or "/tests/" in "/" + f:
        return True
    return (".test." in base or base.startswith("test-")
            or base.endswith(("-qa.mjs", "-qa.js")))


def decide_completion(files, unwired, unfinished, base_failed=(),
                      investigate=False, has_checks=True,
                      new_test_prefix=None):
    """检查全过后的终判（纯函数，供自检模拟）。返回 (terminal, reason)。

    自报未完成不是一票否决：检查全过 + 新测试已接线（unwired 为空）
    + diff 有实质源码改动时签 VERIFIED 并标注 self-report-mismatch
    （SSE 型误伤修复）。源码未改（只写测试，T08 型）或测试未接线
    仍降 NEEDS_REVIEW。基线已红、无机器检查、调查模式改文件照旧降。
    """
    source = [f for f in files
              if not _is_test_or_wiring(f, new_test_prefix)]
    downgrades = []
    mismatch = False
    if investigate:
        downgrades.append("investigation-unexpected-changes:"
                          + ",".join(files))
    if unwired:
        downgrades.append("unwired-new-tests:" + ",".join(unwired))
    if unfinished:
        if investigate or unwired or not source:
            downgrades.append("self-reported-unfinished-after-"
                              "budget-exhausted")
        else:
            mismatch = True
    if base_failed:
        downgrades.append("baseline-already-failing:"
                          + ",".join(sorted(base_failed)))
    if downgrades:
        return "NEEDS_REVIEW", ";".join(downgrades)
    if not has_checks:
        return "NEEDS_REVIEW", "no-machine-checks"
    return "VERIFIED", ("checks-pass;self-report-mismatch"
                        if mismatch else "checks-pass")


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

# ---- 经验层（P5 克制版）----
# 错题本默认关：--experience 开启才把通用经验 + 项目片段注入 prompt
# 开头。经验文件人工审批写入（上限 30 条/文件），agent 不许改；
# 是否保留由开/关配对对照（A/B）决定，未验证前不建议默认开。
# 路径约定：契约 experience 字段 {general, project}，相对 ROOT；
# 缺字段时回退 experience/foreman-experience.md +
# experience/<project>.md（存在才加载，缺失记入 meta 不报错）。
def build_experience_block(contract, root, enabled):
    """返回 (注入文本, meta)。enabled=False 时文本为空、meta 记关。
    只读文件、不改任何状态，供自检模拟。"""
    meta = {"enabled": bool(enabled), "files": [], "chars": 0}
    if not enabled:
        return "", meta
    exp = contract.get("experience") or {}
    rels = [exp.get("general") or "experience/foreman-experience.md",
            exp.get("project") or os.path.join(
                "experience", (contract.get("project") or "") + ".md")]
    parts, missing = [], []
    for rel in rels:
        path = rel if os.path.isabs(rel) else os.path.join(root, rel)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                parts.append(f.read().strip())
            meta["files"].append(rel)
        else:
            missing.append(rel)
    if missing:
        meta["missing"] = missing
    if not parts:
        return "", meta
    block = ("Lessons from previous supervised tasks (apply them; "
             "they do not override the task or its checks):\n\n"
             + "\n\n".join(parts))
    meta["chars"] = len(block)
    return block, meta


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
        # 子目录 package.json 接线（pi engine/package.json 型）：
        # 路径按 engine/ 解析，../tests/... 可达即算接线
        os.makedirs(os.path.join(td, "engine"))
        os.makedirs(os.path.join(td, "tests"))
        open(os.path.join(td, "tests/file-path-qa.mjs"), "w").write("// t")
        json.dump({"scripts": {"test": "node ../tests/file-path-qa.mjs"}},
                  open(os.path.join(td, "engine/package.json"), "w"))
        pi_contract = {"allowed_new_test_prefix": "tests/",
                       "check_commands": [{"name": "swarm-qa",
                                           "cmd": ["node",
                                                   "tests/swarm-qa.mjs"]}]}
        check("engine-package-wired",
              unwired_new_tests(td, pi_contract,
                                ["tests/file-path-qa.mjs"]), [])
        # 假接线：echo 提及 / 指向不存在文件 / 相对路径错位都不算
        for fake in ("echo ../tests/file-path-qa.mjs",
                     "node ../tests/does-not-exist-qa.mjs",
                     "node file-path-qa.mjs"):
            json.dump({"scripts": {"test": fake}},
                      open(os.path.join(td, "engine/package.json"), "w"))
            check("fake-wiring-rejected:" + fake,
                  unwired_new_tests(td, pi_contract,
                                    ["tests/file-path-qa.mjs"]),
                  ["tests/file-path-qa.mjs"])
        # 自报未完成终判：T08 型（只写未接线测试）仍拦
        check("t08-still-blocked",
              decide_completion(["scripts/test-fence.mjs"],
                                ["scripts/test-fence.mjs"], True,
                                new_test_prefix="scripts/test-")[0],
              "NEEDS_REVIEW")
        # T08 变体：测试接线了但源码未改，仍拦
        check("wired-test-only-still-blocked",
              decide_completion(["scripts/test-fence.mjs", "package.json"],
                                [], True,
                                new_test_prefix="scripts/test-")[0],
              "NEEDS_REVIEW")
        # SSE 型：源码实改 + 检查全过 + 无未接线，自报未完成放行并标注
        check("sse-self-report-mismatch",
              decide_completion(["server/src/server.ts",
                                 "server/test/sse.test.ts"],
                                [], True,
                                new_test_prefix="server/test/"),
              ("VERIFIED", "checks-pass;self-report-mismatch"))
        # 源码实改但新测试未接线：仍降
        check("source-but-unwired-blocked",
              decide_completion(["engine/main.mjs",
                                 "tests/file-path-qa.mjs"],
                                ["tests/file-path-qa.mjs"], True,
                                new_test_prefix="tests/")[0],
              "NEEDS_REVIEW")
        # 正常完成不标注；基线红仍降
        check("clean-verified",
              decide_completion(["src/a.ts"], [], False),
              ("VERIFIED", "checks-pass"))
        check("baseline-red-still-review",
              decide_completion(["src/a.ts"], [], True,
                                base_failed=("tsc",))[0],
              "NEEDS_REVIEW")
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
    # 经验层：默认关不注入；开则通用+项目按序注入并记 meta
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "experience"))
        open(os.path.join(td, "experience/foreman-experience.md"),
             "w").write("GENERAL")
        open(os.path.join(td, "experience/demo.md"), "w").write("PROJECT")
        exp_contract = {
            "project": "demo",
            "experience": {"general": "experience/foreman-experience.md",
                           "project": "experience/demo.md"}}
        block, meta = build_experience_block(exp_contract, td, False)
        check("experience-off", (block, meta),
              ("", {"enabled": False, "files": [], "chars": 0}))
        block, meta = build_experience_block(exp_contract, td, True)
        check("experience-on-order",
              block.index("GENERAL") < block.index("PROJECT"), True)
        check("experience-on-meta",
              (meta["enabled"], meta["files"], meta["chars"] == len(block)),
              (True, ["experience/foreman-experience.md",
                      "experience/demo.md"], True))
        block, meta = build_experience_block({"project": "nope"}, td, True)
        check("experience-missing-tolerated",
              (meta["files"], len(meta.get("missing", []))),
              (["experience/foreman-experience.md"], 1))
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
    ap.add_argument("--experience", action="store_true",
                    help="注入错题本经验（通用+项目片段）到 prompt 开头；"
                         "默认关，A/B 验证后才建议开")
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
    exp_block, exp_meta = build_experience_block(
        contract, ROOT, args.experience)
    if exp_block:
        prompt = exp_block + "\n\n" + prompt
        print("经验层：已注入 %s（%d 字）"
              % (exp_meta["files"], exp_meta["chars"]), flush=True)
    elif args.experience:
        print("经验层：开启但无可加载文件（missing=%s）"
              % exp_meta.get("missing"), flush=True)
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
            terminal, reason = decide_completion(
                files, unwired, unfinished,
                base_failed=tuple(base_failed),
                investigate=args.investigate,
                has_checks=bool(contract.get("check_commands")),
                new_test_prefix=contract.get("allowed_new_test_prefix"))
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
        "experience": exp_meta,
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
