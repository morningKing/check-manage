# README 大纲

## 1. 接口行为
- `app/health.py`
  - `health()` 返回 `{"status": "ok", "version": "1.0"}`
  - `render_health_json()` 返回与 `health()` 等价的 JSON 字符串

## 2. 运行方式
- 运行时：Python 3.12，仅标准库，无第三方依赖
- 命令行入口：`python -m app.main`，输出健康检查 JSON

## 3. 测试命令与结果
- 测试框架：unittest
- 运行命令：`python -m unittest discover -s tests -v`
- 结果：待实现后填写
