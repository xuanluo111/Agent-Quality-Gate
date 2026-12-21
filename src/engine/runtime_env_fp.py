"""P1-5 运行环境指纹（纯离线、只观测，不改 gate 判定、不切代、不动 cases）。

为什么需要：`requirements.lock` 钉的是「装的时候想要哪些版本」，是意图；而一次评测到底
跑在什么环境上是现实——同一份代码＋同一份数据，换台机器 / 换了 Python / 依赖被就地
升级，openai 客户端的请求体、pydantic 的校验松紧、dotenv 的取值都可能悄悄变，结论就不再
可复现，却没有任何指纹能看出来。本模块记录**实际解析到的**运行环境，把「这次到底是
在什么环境跑出来的」钉进 run 产物，与 harness／prompt／判据代码三件指纹正交互补。

隐私与确定性红线：只记 generic OS 标识（system/release/machine）与包版本，**绝不含
hostname、用户目录、环境变量值、密钥、时间戳**——它们既泄露身份又天然每轮都变，会让
指纹丧失可比性。任一关键依赖解析不到版本时 `complete=False`，报告据此标「记录不完整」，
绝不当作「环境已钉死」（失败关闭，不冒充可复现）。
"""
import hashlib
import json
import platform as _platform
import sys
from typing import Any

RUNTIME_ENV_FP_VERSION = 1
# 会影响判定/序列化/校验/渲染的直接依赖，外加校验后端 pydantic_core。
# 名字固定是为了「缺哪个当场看得见」，而不是随 pip 输出一大坨含平台二进制、跨机不可比的清单。
RUNTIME_ENV_DEPS = ("openai", "pydantic", "pydantic_core", "python-dotenv", "matplotlib")


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dep_versions() -> dict:
    from importlib import metadata

    versions: dict = {}
    for name in RUNTIME_ENV_DEPS:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def runtime_env_fingerprint() -> dict:
    """记录实际运行的 Python/平台/关键依赖版本，并算一个可比对的 digest。

    返回结构稳定：`python` 取解释器版本与实现，`platform` 只取 generic OS 三元组，
    `dependencies` 取上面固定清单的实际解析版本（缺项为 None）。`digest` 由这三块归一后
    派生，任一项变即换号；`complete` 在任一关键依赖缺版本时为 False——缺版本意味着这台
    机器的环境根本没法被如实钉住，报告要显式说不完整，而不是拿半截值冒充可复现。
    """
    python = {
        "version": "%d.%d.%d" % sys.version_info[:3],
        "implementation": _platform.python_implementation(),
    }
    env_platform = {
        "system": _platform.system(),
        "release": _platform.release(),
        "machine": _platform.machine(),
    }
    dependencies = _dep_versions()
    material = {"python": python, "platform": env_platform, "dependencies": dependencies}
    complete = all(dependencies[name] is not None for name in RUNTIME_ENV_DEPS)
    return {
        "schema_version": RUNTIME_ENV_FP_VERSION,
        "python": python,
        "platform": env_platform,
        "dependencies": dependencies,
        "digest": _digest(material),
        "complete": complete,
    }
