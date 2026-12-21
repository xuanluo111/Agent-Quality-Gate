"""P0-2 程序化判据代码指纹（纯离线、只观测，不改 gate 判定、不切代、不动 cases）。

为什么需要：`judge_prompt_fingerprint()` 只钉住裁判的静态指令文本＋采样温度＋reasoning_effort，
`harness_fingerprint()` 只钉住运行期执行框架（scaffold/prompt/tools/retry/model）。
真正把一条轨迹判成 pass/fail 的那段确定性代码——状态断言、裁判输出解析与 verdict 归一、
裁判失效检测、失败归类、门禁阈值——此前不在任何指纹覆盖内（见 CHANGELOG「已知缺口」条）。
后果是：改了判据代码而任何指纹都不变，事后就无法追溯「这一轮的结论是不是换过判定逻辑后得出的」。
本模块从这些模块的真实源码派生指纹，改一处即换号，与上面两个指纹正交互补。
"""
import hashlib
import importlib
import inspect
import json
from typing import Any, Optional

CRITERION_FP_VERSION = 1
# 判定链的五个确定性环节，逐环节取整模块源码求摘要。
CRITERION_COMPONENTS = ("state", "judge", "judge_failure", "gate", "failure_class")
_COMPONENT_MODULES = {
    "state": "src.engine.state",
    "judge": "src.engine.judge",
    "judge_failure": "src.engine.judge_failure",
    "gate": "src.engine.gate",
    "failure_class": "src.engine.failure_class",
}


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_digest(text: str) -> str:
    # 只统一换行；空白、注释和实现文本都是指纹的一部分，改一处就换号。
    return _digest(text.replace("\r\n", "\n"))


def criterion_code_fingerprint() -> dict:
    """对确定性判定链的模块源码逐项求摘要，再算一个跨模块 combined 号。

    为什么按「整模块源码」而不是「逐函数挑选」：逐函数清单会在重命名/搬移时静默丢覆盖，
    而静默丢覆盖正是指纹最不该撒的谎——它自称用于事后追溯漂移，一旦漏项就会在漂移发生时
    仍然报「判据未变」。整模块源码则任何改动都换号（含注释与空白，宁严勿松）。
    **如实声明的重叠（不假装互斥）**：覆盖 `judge.py` 全文会与 `judge_prompt_fingerprint`
    的 prompt 覆盖重叠——这是刻意保留的，两者是独立信号：prompt 变、判据代码变各自都可能换号，
    互不掩盖。combined 只用于「本轮判定链整体是否漂移」的快速比对，不参与任何 pass/fail 判定。
    某个模块源码不可读时该项 digest=None、combined=None，报告据此标「记录不完整」，
    绝不当作「判据未变」（失败关闭，不冒充稳定）。
    """
    components: dict = {}
    for name in CRITERION_COMPONENTS:
        module_path = _COMPONENT_MODULES[name]
        digest: Optional[str]
        try:
            module = importlib.import_module(module_path)
            digest = _source_digest(inspect.getsource(module))
        except (OSError, TypeError, ImportError):
            digest = None
        components[name] = {"path": module_path.replace(".", "/") + ".py", "digest": digest}
    ordered = {name: components[name]["digest"] for name in CRITERION_COMPONENTS}
    combined = _digest(ordered) if all(value for value in ordered.values()) else None
    return {"schema_version": CRITERION_FP_VERSION, **components, "combined": combined}
