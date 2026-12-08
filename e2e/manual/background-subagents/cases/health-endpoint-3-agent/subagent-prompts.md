# 子代理提示词（本次案例实际使用）

父会话通过 `task` 工具下发的 prompt。`description` 是平台归属后台 job 回注的
唯一稳定标识，prep 与 continue 必须不同。

## A main

```text
在批任务工作区（当前目录）实现最小 /health 能力：
1) 创建 app/__init__.py（空）与 app/health.py：health() 返回
   {"status": "ok", "version": "1.0"}，render_health_json() 返回对应 JSON 字符串；
2) 创建 app/main.py：命令行入口，print(render_health_json())，
   可用 python -m app.main 运行；
3) 不要写测试、不要写 README（B/C 负责）。
只输出一行：A_DIFF_SUMMARY=<文件路径与 health() 行为摘要>
```

## B prep

```text
只做准备工作，不要创建/修改 app/ 下的文件，不要依赖任何上游结果：
1) 读取 uploads/repo_spec.txt；
2) 运行 python --version 与 python -m unittest --help 确认测试可用；
3) 只输出一行 PREP_B_DONE。
```

## B continue

```text
追加信息：A_DIFF_SUMMARY=<回注中的值>。
基于该实现补测试：
1) 创建 tests/__init__.py（空）与 tests/test_health.py，用 unittest 覆盖
   health() 返回字段与 render_health_json() 可解析；
2) 运行 python -m unittest discover -s tests -v；
3) 只输出一行 B_TEST_RESULT=passed 或 B_TEST_RESULT=failed:<原因>。
```

## C prep

```text
只做准备工作，不要写 README，不要依赖任何上游结果：
1) 读取 uploads/repo_spec.txt；
2) 在 prep/c_outline.md 写 README 大纲（接口行为、运行方式、测试命令）；
3) 只输出一行 PREP_C_DONE。
```

## C continue

```text
追加信息：B_TEST_RESULT=<回注中的值>。
基于测试结果写 README.md，包含：接口行为、运行方式（python -m app.main）、
测试命令与结果。只输出一行 C_DOC_DONE。
```
