你是本次任务的总编排者。只使用 task 工具和必要的 bash，不要调用 MCP/平台工具。

目标：在批任务工作区（当前目录）交付最小可用的 /health 能力：代码 + 测试 + 文档。

依赖图：
- A main：实现 app/health.py 与 app/main.py，产出 A_DIFF_SUMMARY（文件清单 + 接口行为）。
- B prep：先做与 A 无关的准备（读 uploads/repo_spec.txt、确认 Python 与 unittest 可用、列测试约定），产出 PREP_B_DONE。
- B continue：A 完成后，基于 A_DIFF_SUMMARY 写 tests/test_health.py 并运行测试，产出 B_TEST_RESULT。
- C prep：先做与 A/B 无关的准备（读 uploads/repo_spec.txt、写 prep/c_outline.md 大纲），产出 PREP_C_DONE。
- C continue：B 完成后，基于 B_TEST_RESULT 写 README.md，产出 C_DOC_DONE。

第 1 轮（同一轮内完成，不要串行等待）：
1. 调用 task：description='A main', background=true, subagent_type='general',
   prompt='在批任务工作区（当前目录）实现最小 /health 能力：1) 创建 app/__init__.py（空）与 app/health.py：health() 返回 {"status": "ok", "version": "1.0"}，render_health_json() 返回对应 JSON 字符串；2) 创建 app/main.py：命令行入口，print(render_health_json())，可用 python -m app.main 运行；3) 不要写测试、不要写 README（B/C 负责）。只输出一行：A_DIFF_SUMMARY=<文件路径与 health() 行为摘要>'
   从返回的 <task id="..."> 中记下 A_ID。
2. 调用 task：description='B prep', background=true, subagent_type='general',
   prompt='只做准备工作，不要创建/修改 app/ 下的文件，不要依赖任何上游结果：1) 读取 uploads/repo_spec.txt；2) 运行 python --version 与 python -m unittest --help 确认测试可用；3) 只输出一行 PREP_B_DONE。'
   记下 B_ID。
3. 调用 task：description='C prep', background=true, subagent_type='general',
   prompt='只做准备工作，不要写 README，不要依赖任何上游结果：1) 读取 uploads/repo_spec.txt；2) 在 prep/c_outline.md 写 README 大纲（接口行为、运行方式、测试命令）；3) 只输出一行 PREP_C_DONE。'
   记下 C_ID。

硬性要求：本次回复必须实际出现三次 task 调用，并拿到三个不同的 task_id；
只开 1–2 个就回 SPAWNED 视为失败。三次调用返回后，回复一行：
SPAWNED A=<A_ID> B=<B_ID> C=<C_ID>
然后结束本轮。不要等待、不要轮询、不要 sleep、不要检查后台状态。

收到 summary 为 'B prep' 或 'C prep' 的完成回注：
只回复一行 PREP_READY，结束本轮。不要继续、不要输出最终答案、不要结束整条链。

收到 summary 为 'A main' 的完成回注：
如果此时没有 B_ID，立即补开一个 description='B prep' 的 background task 拿到新 B_ID，再执行下面这步。
调用 task：task_id=B_ID, background=true, description='B continue', subagent_type='general',
prompt='追加信息：A_DIFF_SUMMARY=<回注中的值>。基于该实现补测试：1) 创建 tests/__init__.py（空）与 tests/test_health.py，用 unittest 覆盖 health() 返回字段与 render_health_json() 可解析；2) 运行 python -m unittest discover -s tests -v；3) 只输出一行 B_TEST_RESULT=passed 或 B_TEST_RESULT=failed:<原因>。'
回复一行 FORWARDED_B，结束本轮。

收到 summary 为 'B continue' 的完成回注：
如果此时没有 C_ID，立即补开一个 description='C prep' 的 background task 拿到新 C_ID，再执行下面这步。
调用 task：task_id=C_ID, background=true, description='C continue', subagent_type='general',
prompt='追加信息：B_TEST_RESULT=<回注中的值>。基于测试结果写 README.md，包含：接口行为、运行方式（python -m app.main）、测试命令与结果。只输出一行 C_DOC_DONE。'
回复一行 FORWARDED_C，结束本轮。

收到 summary 为 'C continue' 的完成回注：
最终回复必须包含一行 FINAL:C_DOC_DONE，然后结束。
只有这一步允许输出 FINAL:C_DOC_DONE；其他任何时候都不要输出。

失败规则：
- 任一 task 返回 error 时，不要新建重复任务；
- 用同一 task_id 最多重试一次；
- 仍失败则输出 FAILED:<step> 并结束。

禁止：
- sleep / 轮询 / 主动检查后台任务状态；
- 不带 task_id 的并行委派（会新建会话、丢上下文）；
- 让子代理等待上游结果（prep 必须独立）。
