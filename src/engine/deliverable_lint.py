"""交付物正文的引用路径核验（对外声明的机器化守门）。

为什么需要这一项：对外产物里每写一个 `reports/...`、`cases/...` 路径，都是在向读者
承诺「克隆本仓库后你能按这个路径找到一手件」。这类话术最容易悄悄失效——改题、重跑、
清理目录之后，正文里的指针不会自己跟着动，而它红了也不会被任何判据发现。本轮实测就
抓到过 aqg-2611 报告写着「逐场明细在 reports/runs/<run_id>/」而逐场件根本不入库。

口径（刻意分三类，混起来会误伤，也会随机器漂移）：
- ``missing``：本机没这个文件，**且也没有任何 `.gitignore` 规则能解释它** → 真死链（写错了），
  无条件判红，不给豁免。
- ``untracked``：本机存在但没进版本库 → 克隆者拿不到，须逐条登记理由才可放行。
- ``ignored``：本机不存在，但被 `.gitignore` 规则排除 → 属「设计上不随仓库分发」的派生件。
  它与 `untracked` 的**对外后果完全相同**（克隆者就是拿不到），因此同样要求登记理由。
  没有这一类，同一份正文会在「作者机存在→untracked→绿」与「克隆里不存在→missing→永红」
  之间漂移，一条只在克隆里红的自检等于把 CI 永久钉红（12-09 实测踩过）。
- 通配符与 ``<占位符>`` 形态无法静态判定，跳过并**明写条数**，不伪装成"已核过"。

只读：本模块不写任何文件、不改交付物正文。
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Set

# 仓库内一级目录白名单：只有这些前缀的反引号片段才当路径看，避免把 `pip install x` 之类误判
_ROOT_DIRS = (
    "reports",
    "cases",
    "docs",
    "deliverables",
    "scripts",
    "src",
    "tests",
    "workspace",
    "logs",
)

_CODE_SPAN_RE = re.compile(r"`([^`\n]{1,200})`")
# 从命令串里再抽一次路径（如 `python scripts/pack_originality.py --help`）
# 路径字符集：本仓库大量**中文文件名**，只收 ASCII 会把 `deliverables/x/01-评测报告.md`
# 截断成 `…/01-` 造成假红；改用 `\w`（含中文）+ 路径符号，中文标点（，。、；：）不属 `w` 会自然断开。
# 这里的 `, * ? < >` 不是为了“匹配”它们，而是为了**不截断**它们——否则
# `reports/runs/<run_id>/` 会在 `<` 处被切掉，剩下的 `reports/runs/` 反而溜过通配拦截。
_TOKEN_RE = re.compile(r"(?<![\w./-])((?:%s)/[\w./\-{}*,<>]+)" % "|".join(_ROOT_DIRS))
# 只把「真无法静态判定」的形态拦下：通配、占位符、模板双花括号。
# 注：`summary.{json,md}` 是**枚举**而不是通配，由 expand_braces 展开，不得归到这里。
_WILDCARD_RE = re.compile(r"[*?]|<[A-Za-z_][\w-]*>|\{\{[^}]*\}\}")

_TRAILING_STRIP = ".,;:，。；：、)]"

KIND_MISSING = "missing"
KIND_UNTRACKED = "untracked"
KIND_IGNORED = "ignored"


@dataclass
class Finding:
    file: str
    ref: str
    kind: str
    detail: str

    def render(self) -> str:
        return f"{self.file} → `{self.ref}`（{self.kind}：{self.detail}）"


@dataclass
class Exemptions:
    """``ref_exemptions`` 按路径放行，``scope_exemptions`` 按整篇/整目录放行。"""

    ref: Dict[str, dict]
    scope: Dict[str, dict]

    def covers_ref(self, ref: str) -> bool:
        """豁免必须带理由：只写个路径占位不放行（与豁免清单 note 里的铁律②同口径）。"""
        meta = self.ref.get(ref) or {}
        return bool(meta.get("reason"))

    def covers_file(self, rel: str) -> bool:
        for prefix, meta in self.scope.items():
            if rel == prefix or rel.startswith(prefix.rstrip("/") + "/"):
                if meta.get("reason"):
                    return True
        return False


def load_exemptions(path: Path) -> Exemptions:
    """豁免清单缺失即空集（新退化一律判红），存在但 JSON 坏则抛错——静默失权比判红危险。"""
    if not Path(path).exists():
        return Exemptions(ref={}, scope={})
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return Exemptions(
        ref={k: v for k, v in (payload.get("ref_exemptions") or {}).items()},
        scope={k: v for k, v in (payload.get("scope_exemptions") or {}).items()},
    )


def expand_braces(token: str) -> List[str]:
    """把 ``summary.{json,md}`` 展开成两条；无花括号时原样返回。"""
    m = re.match(r"^(.*)\{([A-Za-z0-9,.\- ]+)\}$", token)
    if not m:
        return [token]
    head, body = m.group(1), m.group(2)
    return [f"{head}{part}" for part in (p.strip() for p in body.split(",") if p.strip())]


def extract_refs(text: str) -> Sequence[str]:
    """抽出代码片段里的仓库相对路径候选；返回顺序稳定、已去重。"""
    out: List[str] = []
    for span in _CODE_SPAN_RE.findall(text):
        span = span.strip()
        candidates: List[str] = []
        # 整串当路径的前提是它真是“一个” token；含空白的多是命令或叙述，只从中抽 token
        if span.startswith(_ROOT_DIRS) and " " not in span:
            # 再切一次：`reports/x/summary.{json,md}与下文` 这类尾随中文粘连
            sub = _TOKEN_RE.findall(span)
            candidates.extend(sub or [span])
        candidates += [t for t in _TOKEN_RE.findall(span) if t != span]
        for cand in candidates:
            cand = cand.rstrip(_TRAILING_STRIP)
            # 带锚点/行号的后缀（README.md#L10、gate.py:120）剥回纯路径
            cand = re.split(r"[#:]", cand, maxsplit=1)[0]
            if cand.startswith("./"):
                cand = cand[2:]
            if _WILDCARD_RE.search(cand):
                continue  # 通配与占位符交给人读，不静态判定
            if not cand:
                continue
            for expanded in expand_braces(cand):
                if expanded not in out:
                    out.append(expanded)
    return out


def filter_ignored(root: Path, candidates: Iterable[str]) -> Set[str]:
    """从「本机不存在」的引用里挑出被 `.gitignore` 规则排除的那些。

    退码语义：0＝有命中、1＝全不命中（两者都是正常答案）；其它＝问题根本没问成，
    **必须抛错**——当成「没被忽略」会把派生件误判成死链，当成「全被忽略」会静默放行。
    """
    paths = sorted({c for c in candidates if c})
    if not paths:
        return set()
    proc = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "--stdin", "-z"],
        input="\0".join(paths),
        capture_output=True,
        text=True,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"git check-ignore 失败（rc={proc.returncode}）：{proc.stderr.strip()[:120]}"
        )
    return {p for p in proc.stdout.split("\0") if p}


def list_tracked(root: Path) -> Set[str]:
    """已跟踪文件集合。

    必须关掉 ``core.quotepath``：git 默认把非 ASCII 文件名八进制转义并加引号，
    本仓库大量中文路径会因此整批假阴性（实测踩过）。
    """
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "ls-files", "-z"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files 失败（rc={proc.returncode}）：{proc.stderr.strip()[:120]}")
    return {p for p in proc.stdout.split("\0") if p}


def _has_tracked_descendant(rel: str, tracked: Set[str]) -> bool:
    prefix = rel.rstrip("/") + "/"
    return any(t == rel or t.startswith(prefix) for t in tracked)


def check_ref(rel: str, root: Path, tracked: Set[str], ignored: Set[str] = frozenset()) -> str | None:
    """返回 None 表示克隆者可得；否则给出失效类型。

    ``ignored`` 缺省为空集，意味着调用没提供 ignore 信息时「本机不存在」一律当**死链**——
    这是故意选向更严的一侧，不拿「说不清」当放行理由。
    """
    local = root / rel
    if not local.exists():
        return KIND_IGNORED if rel in ignored else KIND_MISSING
    if rel in tracked or _has_tracked_descendant(rel, tracked):
        return None
    return KIND_UNTRACKED


def lint_document(
    doc_rel: str,
    root: Path,
    tracked: Set[str],
    exemptions: Exemptions,
    ignored: Set[str] = frozenset(),
    refs: Sequence[str] | None = None,
) -> Dict[str, list]:
    """核验一份正文；整篇被 scope 豁免时不扫，但仍回报条数供人复核。

    ``refs`` 由 `lint_docs` 预算好传入（它需要先扫一遍全文才能知道哪些引用本机不存在）；
    不传则自己读文并抽取。
    """
    if refs is None:
        refs = extract_refs((root / doc_rel).read_text(encoding="utf-8"))
    result = {"findings": [], "refs": list(refs), "exempted": [], "scoped": False}
    if exemptions.covers_file(doc_rel):
        result["scoped"] = True
        return result
    for ref in refs:
        kind = check_ref(ref, root, tracked, ignored)
        if kind is None:
            continue
        if kind in (KIND_UNTRACKED, KIND_IGNORED) and exemptions.covers_ref(ref):
            result["exempted"].append(ref)
            continue
        result["findings"].append(
            Finding(
                doc_rel,
                ref,
                kind,
                {
                    KIND_MISSING: "仓库内不存在该路径，且没有 .gitignore 规则能解释它",
                    KIND_UNTRACKED: "存在但未进版本库，克隆者拿不到",
                    KIND_IGNORED: "被 .gitignore 刻意排除，克隆者拿不到",
                }[kind],
            )
        )
    return result


def lint_docs(
    root: Path,
    docs: Iterable[Path],
    exemptions: Exemptions,
    tracked: Set[str] | None = None,
    ignored: Set[str] | None = None,
) -> Dict[str, object]:
    """逐份核验交付物正文。

    ``tracked`` 可注入，便于对非 git 环境（造出来的临时树）单测判定链；缺省才去跑
    `git ls-files`——生产侧不传它，以保持「取不到集合就抛错」的失败关闭。
    ``ignored`` 同理：注入 tracked 时不去问 git（退为空集，即本机不存在的引用一律
    当死链，往严的一侧靠）；生产侧才用 `git check-ignore` 定它。
    """
    root = Path(root)
    git_backed = tracked is None
    tracked = list_tracked(root) if tracked is None else tracked
    doc_list = [Path(d) for d in docs]
    # 先抽全量引用，再把「本机不存在」的那批一次性交给 git 定它是不是被刻意排除的派生件
    per_doc = []
    ghosts: Set[str] = set()
    for doc in doc_list:
        rel = str(doc.relative_to(root))
        refs = list(extract_refs((root / rel).read_text(encoding="utf-8")))
        per_doc.append((rel, refs))
        ghosts.update(r for r in refs if not (root / r).exists())
    if ignored is None:
        ignored = filter_ignored(root, ghosts) if git_backed else set()
    findings: List[Finding] = []
    exempted: List[str] = []
    checked: List[str] = []
    scoped_files: List[str] = []
    for rel, refs in per_doc:
        one = lint_document(rel, root, tracked, exemptions, ignored, refs)
        findings.extend(one["findings"])
        exempted.extend(f"{rel} → `{r}`" for r in one["exempted"])
        checked.extend(f"{rel} → {r}" for r in one["refs"])
        if one["scoped"]:
            scoped_files.append(rel)
    return {
        "findings": findings,
        "files": len(doc_list),
        "refs": len(checked),
        "checked": checked,
        "exempted": exempted,
        "scoped_files": scoped_files,
    }
