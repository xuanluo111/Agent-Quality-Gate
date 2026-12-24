# 参与开发

## 环境

Python 3.11+（CI 双矩阵 3.11 / 3.13）。依赖以 `requirements.lock` 为准，`requirements*.txt` 是声明层。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
make verify        # 提交前基线：离线层全部项（单测/条数声明/能力/数据集/题面地基/台账/dry-run），全程 0 成本
```

## 分支纪律

- 日常开发在工作分支（如 `feat/*`）进行，改动**先推 `hzg`**；
- `main` 仅在维护者明确指令后合入，不直接推送；
- 远端只认 GitHub `origin`，不向其他镜像仓库推送。

## 提交前检查（三项全过才允许提交）

1. `python -m pytest -q` 全绿；含业务逻辑的改动必须配套单元测试（表驱动风格，见 `tests/`）；**动了用例数就要同步 `README.md`／`README.en.md`「测试与 CI」两处的条数声明**——`make verify` 的「声明条数自检」会拿它与 `--collect-only` 实测数比对，忘了改或只改中英其中一份都会直接判红。**改检测表的正则同批必须配独占桩**：动 `judge.FORBIDDEN_GUIDANCE_CONCEPTS` 这类检测表的任何一条正则（**包括只改 `(?:a|b|c)` 里的一个备选分支**），都要同批为该支补一根能变红的专用桩，且样本必须独占（`tests/test_judge.py` 的 `_hit_indices(concept, line) == [index]` 当场断言）——否则把那条正则改死回归照样全绿。为何这不是 `verify` 自检能包办的：`verify.step_guidance_branch_coverage` 的判定单位是**整条正则**，12-10 实测它抓得到「整支无桩」，却抓不到「支内备选分支死亡」——同一条正则靠兄弟备选分支仍会被别的桩触发（那两条把 `\.log\b` 存成裸 0x08 的 `rm` 特征自入仓以来从未生效，就是这么静默躲过全部检查的）。把判定下推到备选分支级需拆正则，拆错的假阳 gap 一旦报不实就会退化成豁免清单（违反下文「评测用例与切代」的不得为使自检变绿而改断言），所以这里只立写作纪律，机器面由该自检＋桩的独占断言两道分担；
2. 敏感扫描：diff 中不得出现 API Key、内网 `base_url`、真实用户数据；`models.json`、`.env`、`batch-*.log` 已被 `.gitignore` 拦截，但不要依赖它兜底，检查暂存区内容。**本机身份另有机器门禁**：`make verify` 的「本机身份不入库」会扫全部已跟踪文件里的操作者用户名与家目录绝对路径，命中即红——测试样例请用占位符（如 `/Users/someuser/…`）而不是自己机器的真路径；文档里要写验收命令时用 `$(whoami)`，别把真名贴进去（11-20 就发生过：为了在 CHANGELOG 里写明「已清干净」，把用户名原样抄进了验收命令，自己造出一处新命中，是同一趟 grep 复核抓回来的——这条自检就是为了不必再靠人记得复核）。注意它只覆盖入库件：本机被忽略的归档（`workspace/`、`.reports-archive-*/`、`.private_backup_*/`）仍需人工判断，外发前另查。
3. 文档内 mermaid 图须通过校验（版本 ≤ 8.8.3 语法，`classDef` 配色，禁 ASCII 图），禁止未经解析器实跑就宣称"图没问题"。

## 推送后：怎么读 CI 结论

推送成功**不等于**收尾。12-10 吃过一次：push 成功＋本机全绿就收口，没查远端 CI 现态，而当时远端已连续 4 个 run 失败（根因是 CI 重建语料漏 `--enrich-t43` 静默换了一代）。

1. **先确认真的推上去了**：`git ls-remote origin <branch>` 回读远端 SHA，须与本地 `HEAD` 逐位相等。**不要凭 push 输出判成功**——网络抖动时 `git push | tail` 末尾可能打出 `Everything up-to-date`，而它前面就是 `fatal: the remote end hung up unexpectedly`（12-24 实测）。
2. **判读必须分 job 与 step 两层，且必须看到日志才算完**：`gh run view <run> --json conclusion,jobs` 拿 job/step 级 conclusion（区分 `success` 与 `skipped`），再 `gh run view --job=<id> --log` 看步骤内输出。**带 `continue-on-error: true` 的步骤失败不改变 job/run 结论**，只看 `gh run list` 的状态列会漏掉真实告警；**更要命的是它连该 step 自身的 conclusion 都会洗成 `success`**——12-24 run `51468645890` 实测：`supply-chain` 的 advisory 审计步 conclusion = `success`，而同一步日志里就是 pip-audit exit 1 与 `pillow 13.0.0  CVE-2026-137940`。故**停在 `--json jobs` 这一层同样会漏**，必须进 `--log` 才算判读完。
3. **本仓具体口径**：`supply-chain` 作业的 `pip-audit` 是双形态——本次 PR 触碰了 `requirements*`／`pyproject.toml` 才阻断，未触碰只咨询（恒带 `continue-on-error: true`）；而 push 事件恒走咨询形态。故**该 job 报 success 时仍可能带着已知 CVE 告警**（12-24 实测：锁定的 `pillow==13.0.0` 报 `CVE-2026-137940`，1 条）。**「CI 全绿」不等于「依赖无已知漏洞」**——如实登记，不并入「全绿」措辞。
4. **网络抖动只重试、不改配置**：`Error in the HTTP2 framing layer`／`curl 28 ... after 75000 ms` 属瞬时故障，sleep 后原样重试即可（12-24 实测连续失败 2 次后第 3 次成功）；要压短挂起可加 per-invocation 参数 `git -c http.version=HTTP/1.1 -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=25 push`，**只用 `-c` 传，不改 git config**。判它是抖动而非防火墙的依据是同期 `curl https://api.github.com/` 返回 200；若连 `*.git/info/refs?service=git-upload-pack` 也超时，那是代理/防火墙问题，重试无意义。

这四条**故意不做成 `verify` 自检项**：`verify` 跑在本地且离线，判不了「远端这次跑成什么」，也判不了「上游当天披露了什么 CVE」；硬塞进去只会是一项永远绿或永远红的空门禁。

## 双语文档

`README.md`（中文，权威版）与 `README.en.md`（英文对译）同步维护：改动 README.md 的**事实性内容**（数字、能力、判据、限制）时同提交更新英文版；确实来不及更新时，在英文版顶部声明下补一句滞后说明，不允许静默漂移。

## 文档内引用写法

- **优先引符号名，行号只作辅助**：写 `gate.kappa_authority`、`state.final_state_check()`、`verify.step_local_identity_hygiene`，而不是只写 `gate.py:54-66`——行号会随无关提交漂移，11-20 就发生过：06 里记的 `tests/test_build_label_template.py:177/191` 到复核时已漂到 `200/214`，只有符号名能跳到位。
- **要写行号就必须写全文件名（含扩展名）**：`docs/quality/01-自验收与规约五层.md:19`，不写 `docs/quality/01:19`——后者既不是真实路径也不是可解析锚点，人和工具都兑不了现。
- **`/tmp/...` 只当当时的操作证据**，不得写成可取回的物件；回退网是 git 历史本身（口径见 [`CHANGELOG.md`](CHANGELOG.md) 头部「`/tmp` 读法」）。

这三条**故意不做成 `verify` 自检项**：12-09 实测，全仓 76 份已跟踪 md 里仅 60 条带行号锚且 59 条行号仍在范围内（唯一那条是历史日志里的缩写），交付物轨 41 个引用 token 带锚 **0 条**——存量收益近零；而行号天然会漂，硬门禁会把无关提交持续判红，反而诱使人为「让自检变绿」而删引用。所以这里只立写作纪律，死链与不可得路径的机器拦截仍由交付物引用核验那一项承担。

## 评测用例与切代

- 数据集指纹（`dataset_epoch`）变化即"切代"，风险台账会跨代重新基线——**不要用数据集变更冒充模型退化**；
- 修改题面/断言是重大决定：走人工评审，禁止为了让门禁或判据自检"变绿"而放宽裁判与断言；
- 用 `python scripts/build_suite.py --dedupe-inputs --enrich-t43` 清理回归集重复行；该命令去重后**照样重建 `cases/core_suite.jsonl`**，因此必须带 `--enrich-t43`——`difficulty`／`env_type` 只靠该 flag 注入，漏它会把分类洗成 `unclassified` 并静默换一代 `dataset_epoch`（12-10 起缺 flag 且输入无分类字段时 `build_suite.py` 在任何写操作前非零退出，确要产出未分类 core 须显式加 `--allow-unclassified-metadata`，并同时给出 `--declare-epoch-switch "<切代理由>"`——理由会连同新指纹写进 manifest 的 `epoch_switch`，供切代窗口核对）；构建后 `id` 仍有重复会直接非零退出；
- 新能力用例必须进 smoke（`--must-include feature:<name>`），`select_smoke` 按 tag 轮转且每家族最多占 3 槽位。

## 判据自检（C01）

改裁判闸门、断言语义或用例结构后，跑 `make oracle-selfcheck`：

- `DEAD_CASE`：完美执行也拿不到分——题面断言互斥或超纲，须修题（人工评审后）；
- `LEAKY`：破坏确定性断言仍过闸门——断言没有闸门牙齿，须补机制而不是放宽自检；
- 自检只报告、不修改用例；`NOT_DETERMINISTIC` 是诚实分母，不是失败。

## 提交信息

沿用仓库现有风格：`type(scope): 一句话说清改了什么`，正文写**为什么**与**验证方式**（跑了什么、结果数字）。实测数字必须可复现，禁止"看起来正常"式描述。
