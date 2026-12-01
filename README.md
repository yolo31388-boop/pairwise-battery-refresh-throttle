# pairwise-battery-refresh-throttle

## 领域

应用开发

## 主题

省电模式刷新节流与在途合并

## 说明

六个修复点与对应机制（实现位于 `mobile/refreshthr.py` 的 `RefreshThrottler`）：

| 修复点 | 入口 | 机制 |
| --- | --- | --- |
| 请求按在途合并 | `rfr_inflight_merge` | 同 key 已有在途请求时只挂接不重发，回前台的爆发触发合并为一个请求 |
| 新鲜度按单调时基 | `rfr_monotonic_base` | 统一使用单调时钟（`ManualClock`/`MonotonicClock` 封装 `time.monotonic`），休眠时间如实计入缓存年龄 |
| 响应按请求序号丢弃 | `rfr_seq_discard` | 每个请求带单调递增序号，只接受当前在途序号的响应，乱序/迟到响应按 `stale_seq`/`unknown_seq`/`no_inflight` 丢弃 |
| 骨架按状态复位 | `rfr_skeleton_reset` | 骨架由“在途且无缓存”权威状态推导，响应落地、省电降级、页面隐藏都会复位，不依赖动画回调 |
| 唤醒按用户开关 | `rfr_user_switch` | 关闭后台刷新即解除全部定时器/后台任务，`fire_due` 二次校验，任何唤醒路径都被封死 |
| 刷新按可见性调度 | `rfr_visibility_sched` | 前台武装轮询定时器、后台武装后台任务；回前台只对过期缓存发自动刷新，且同样走在途合并 |

辅助入口：`load/build/render/validate/metrics/audit/fallback/determinism/replay_refreshthr`，
分别负责快照恢复、构造、视图模型、不变量校验、指标、事件审计、降级视图、确定性双跑和事件回放。

## 目录

- `mobile/__init__.py`
- `mobile/refreshthr.py`：控制器 + 15 个入口函数，仅依赖标准库，时钟与事件可注入
- `tests/test_refreshthr.py`：15 个契约用例
- `tests/test_scenarios.py`：28 个行为用例，覆盖省电、休眠、乱序响应、开关与前后台场景
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：43 个用例全部通过。
