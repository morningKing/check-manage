# Health Service (minimal Python project)

一个仅使用标准库的最小 Python 工程，提供健康检查接口。

- 运行时：Python 3.12，无第三方依赖
- 源码：`app/`，测试：`tests/`（unittest）

## 1. 接口行为

`app/health.py`：

- `health()` 返回字典：`{"status": "ok", "version": "1.0"}`
- `render_health_json()` 返回与 `health()` 等价的 JSON 字符串（`json.dumps(health())`）

## 2. 运行方式

命令行入口输出健康 JSON：

```bash
python -m app.main
```

输出示例：

```
{"status": "ok", "version": "1.0"}
```

## 3. 测试命令与结果

测试命令：

```bash
python -m unittest discover -s tests -v
```

测试结果：`B_TEST_RESULT=passed`
