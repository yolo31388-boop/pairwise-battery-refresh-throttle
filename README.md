# pairwise-battery-refresh-throttle

## 领域

应用开发

## 主题

省电模式刷新节流与在途合并

## 说明

请求按在途合并、新鲜度按单调时基、响应按请求序号丢弃。

## 目录

- `mobile/__init__.py`
- `mobile/refreshthr.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_refreshthr.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
