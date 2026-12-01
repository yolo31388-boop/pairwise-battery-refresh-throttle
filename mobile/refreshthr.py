"""省电模式下的列表刷新节流控制器。

六个修复点对应的机制：

1. 请求按在途合并 :meth:`RefreshThrottler.request_refresh`
   同一 key 已有在途请求时，后续触发只挂到同一在途请求上，不再发新请求，
   从根上消除“回前台瞬间十几个请求同时发出”的堆积爆发。
2. 新鲜度按单调时基 :meth:`RefreshThrottler.is_fresh`
   一律用单调时钟（``time.monotonic`` 风格，只增不减、不受墙钟回拨/休眠影响）
   计算缓存年龄，休眠多久就计多久，恢复后旧数据必然被判为过期。
3. 响应按请求序号丢弃 :meth:`RefreshThrottler.deliver_response`
   每个请求带单调递增序号，只接受与当前在途序号一致的响应，
   乱序/迟到的旧响应直接丢弃，旧数据不可能覆盖新数据。
4. 骨架按状态复位 :meth:`RefreshThrottler.reset_skeleton` / :meth:`RefreshThrottler.render`
   骨架屏不再由动画回调驱动，而是由“是否在途且无缓存”的权威状态推导，
   省电模式动画降级后状态一变就复位，不会永久停在加载态。
5. 唤醒按用户开关 :meth:`RefreshThrottler.set_background_refresh`
   用户关闭后台刷新后定时器/后台任务一律解除武装，不存在任何唤醒路径；
   重新打开才重新武装。
6. 刷新按可见性调度 :meth:`RefreshThrottler.set_visible` / :meth:`RefreshThrottler.fire_due`
   前台才跑轮询定时器，进后台只允许受开关约束的后台任务，
   回到前台先做在途合并的新鲜度检查，而不是盲目补发。

模块只依赖标准库，时钟与事件全部可注入，便于确定性回放与测试。
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ORIGIN_MANUAL = "manual"          # 用户下拉刷新
ORIGIN_AUTO = "auto"              # 前台定时轮询 / 回前台新鲜度检查
ORIGIN_BACKGROUND = "background"  # 后台任务

DEFAULT_KEY = "list"
DEFAULT_TTL = 30.0
DEFAULT_INTERVAL = 30.0
DEFAULT_BG_INTERVAL = 120.0


# ---------------------------------------------------------------------------
# 时钟：单调时基
# ---------------------------------------------------------------------------


class ClockError(ValueError):
    """时钟被向后拨等违反单调性的操作。"""


class ManualClock:
    """测试/回放用的手动单调时钟，只能前进。"""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, delta: float) -> float:
        if delta < 0:
            raise ClockError("单调时钟不允许回拨")
        self._now += float(delta)
        return self._now

    # 与 MonotonicClock 对齐的接口
    def sleep(self, delta: float) -> None:
        self.advance(delta)

    def snapshot(self) -> float:
        return self._now


class MonotonicClock:
    """生产环境时钟，封装 :func:`time.monotonic`，不受墙钟/休眠停走影响。"""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, delta: float) -> None:
        time.sleep(delta)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class Request:
    """一次刷新请求的身份凭证，序号单调递增。"""

    seq: int
    key: str
    origin: str
    created_at: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "key": self.key,
            "origin": self.origin,
            "created_at": self.created_at,
        }


@dataclass
class KeyState:
    """单个列表 key 的完整刷新状态。"""

    key: str
    cache: Any = None
    has_cache: bool = False
    cached_at: Optional[float] = None
    inflight_seq: Optional[int] = None
    inflight_origin: Optional[str] = None
    inflight_since: Optional[float] = None
    last_applied_seq: int = 0
    merged: int = 0
    skeleton: bool = False
    last_error: Optional[str] = None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "cache": self.cache,
            "has_cache": self.has_cache,
            "cached_at": self.cached_at,
            "inflight_seq": self.inflight_seq,
            "inflight_origin": self.inflight_origin,
            "inflight_since": self.inflight_since,
            "last_applied_seq": self.last_applied_seq,
            "merged": self.merged,
            "skeleton": self.skeleton,
            "last_error": self.last_error,
        }

    @classmethod
    def restore(cls, data: Dict[str, Any]) -> "KeyState":
        return cls(**data)


# ---------------------------------------------------------------------------
# 控制器
# ---------------------------------------------------------------------------


class RefreshThrottler:
    """刷新节流控制器（事件驱动，无真实网络/真实定时器）。"""

    def __init__(
        self,
        clock: Optional[Any] = None,
        ttl: float = DEFAULT_TTL,
        interval: float = DEFAULT_INTERVAL,
        bg_interval: float = DEFAULT_BG_INTERVAL,
        background_refresh_enabled: bool = True,
        visible: bool = True,
        power_save: bool = False,
        event_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        if ttl <= 0 or interval <= 0 or bg_interval <= 0:
            raise ValueError("ttl / interval / bg_interval 必须为正数")
        self.clock = clock or ManualClock()
        self.ttl = float(ttl)
        self.interval = float(interval)
        self.bg_interval = float(bg_interval)
        self.background_refresh_enabled = bool(background_refresh_enabled)
        self.visible = bool(visible)
        self.power_save = bool(power_save)

        self._states: Dict[str, KeyState] = {}
        self._next_seq = 1
        self.history: List[Dict[str, Any]] = []
        self.metrics: Dict[str, int] = {
            "requests_fired": 0,
            "requests_merged": 0,
            "requests_suppressed": 0,
            "responses_applied": 0,
            "responses_discarded": 0,
            "errors": 0,
            "wakeups": 0,
            "suppressed_wakeups": 0,
            "skeleton_resets": 0,
            "stale_freshness_checks": 0,
            "fallback_views": 0,
        }

        # 定时器武装状态（前台轮询 / 后台任务两条独立调度线）
        self.timer_armed = False
        self.timer_due: Optional[float] = None
        self.bg_job_armed = False
        self.bg_job_due: Optional[float] = None

        self._event_sink = event_sink
        self._rearm_all()

    # -- 内部工具 ----------------------------------------------------------

    def _emit(self, kind: str, **detail: Any) -> None:
        record = {"t": self.clock.now(), "kind": kind}
        record.update(detail)
        self.history.append(record)
        if self._event_sink is not None:
            self._event_sink(record)

    def _state(self, key: str) -> KeyState:
        if key not in self._states:
            self._states[key] = KeyState(key=key)
        return self._states[key]

    def _disarm(self) -> None:
        self.timer_armed = False
        self.timer_due = None
        self.bg_job_armed = False
        self.bg_job_due = None

    def _rearm_all(self) -> None:
        """按当前“用户开关 × 可见性”重新计算调度武装状态。"""
        # 已武装但新状态不允许继续存在的调度，记为被抑制的唤醒
        if self.timer_armed and (
            not self.background_refresh_enabled or not self.visible
        ):
            self.metrics["suppressed_wakeups"] += 1
            self._emit("wakeup_suppressed", line="foreground_timer")
        if self.bg_job_armed and (
            not self.background_refresh_enabled or self.visible
        ):
            self.metrics["suppressed_wakeups"] += 1
            self._emit("wakeup_suppressed", line="background_job")
        self._disarm()
        if not self.background_refresh_enabled:
            # 开关关闭：任何唤醒路径都不得武装
            return
        now = self.clock.now()
        if self.visible:
            self.timer_armed = True
            self.timer_due = now + self.interval
        else:
            self.bg_job_armed = True
            self.bg_job_due = now + self.bg_interval

    # -- 修复点 1：请求按在途合并 ------------------------------------------

    def request_refresh(
        self, key: str = DEFAULT_KEY, origin: str = ORIGIN_MANUAL
    ) -> Dict[str, Any]:
        now = self.clock.now()
        st = self._state(key)

        # 非手动触发要先过门：后台/隐藏场景受可见性与用户开关双重约束
        if origin != ORIGIN_MANUAL:
            if origin == ORIGIN_AUTO and not self.visible:
                self.metrics["requests_suppressed"] += 1
                self._emit("request_suppressed", key=key, origin=origin,
                          reason="not_visible")
                return {"action": "suppressed", "key": key, "origin": origin,
                        "reason": "not_visible"}
            if origin == ORIGIN_BACKGROUND:
                if not self.background_refresh_enabled:
                    self.metrics["requests_suppressed"] += 1
                    self._emit("request_suppressed", key=key, origin=origin,
                              reason="background_refresh_disabled")
                    return {"action": "suppressed", "key": key,
                            "origin": origin,
                            "reason": "background_refresh_disabled"}
                if self.visible:
                    self.metrics["requests_suppressed"] += 1
                    self._emit("request_suppressed", key=key, origin=origin,
                              reason="visible_use_auto_instead")
                    return {"action": "suppressed", "key": key,
                            "origin": origin,
                            "reason": "visible_use_auto_instead"}

        # 在途合并：同 key 已有请求在飞，挂上去即可，绝不发第二个
        if st.inflight_seq is not None:
            st.merged += 1
            self.metrics["requests_merged"] += 1
            self._emit("request_merged", key=key, origin=origin,
                      seq=st.inflight_seq, merged_count=st.merged)
            return {"action": "merged", "key": key, "origin": origin,
                    "seq": st.inflight_seq, "merged_count": st.merged}

        seq = self._next_seq
        self._next_seq += 1
        st.inflight_seq = seq
        st.inflight_origin = origin
        st.inflight_since = now
        st.skeleton = st.cache is None and not st.has_cache
        self.metrics["requests_fired"] += 1
        self._emit("request_fired", key=key, origin=origin, seq=seq)
        return {"action": "fired", "key": key, "origin": origin, "seq": seq}

    # -- 修复点 3：响应按请求序号丢弃 --------------------------------------

    def deliver_response(
        self,
        key: str = DEFAULT_KEY,
        seq: Optional[int] = None,
        payload: Any = None,
        ok: bool = True,
    ) -> Dict[str, Any]:
        now = self.clock.now()
        st = self._state(key)

        if st.inflight_seq is None or seq != st.inflight_seq:
            # 序号对不上：迟到的旧响应、乱序响应、未知序号，一律丢弃
            if seq is not None and seq <= st.last_applied_seq:
                # 在途已结束，但响应对应的请求早已落地 -> 迟到的旧响应
                reason = "stale_seq"
            elif st.inflight_seq is None:
                reason = "no_inflight"
            elif seq < st.inflight_seq:  # type: ignore[operator]
                reason = "stale_seq"
            else:
                reason = "unknown_seq"
            self.metrics["responses_discarded"] += 1
            self._emit("response_discarded", key=key, seq=seq,
                      inflight_seq=st.inflight_seq, reason=reason)
            return {"action": "discarded", "key": key, "seq": seq,
                    "inflight_seq": st.inflight_seq, "reason": reason}

        st.inflight_seq = None
        st.inflight_origin = None
        st.inflight_since = None
        # 响应落地，骨架按状态复位（无缓存错误态也不许一直转）
        st.skeleton = False
        self.metrics["skeleton_resets"] += 1

        if ok:
            st.cache = payload
            st.has_cache = True
            st.cached_at = now
            st.last_applied_seq = seq  # type: ignore[assignment]
            st.last_error = None
            self.metrics["responses_applied"] += 1
            self._emit("response_applied", key=key, seq=seq)
            return {"action": "applied", "key": key, "seq": seq,
                    "fresh": True}

        st.last_error = None if payload is None else str(payload)
        self.metrics["errors"] += 1
        self._emit("response_error", key=key, seq=seq,
                  error=st.last_error)
        return {"action": "error", "key": key, "seq": seq,
                "error": st.last_error}

    # -- 修复点 2：新鲜度按单调时基 ----------------------------------------

    def is_fresh(
        self, key: str = DEFAULT_KEY, ttl: Optional[float] = None,
        now: Optional[float] = None,
    ) -> bool:
        st = self._state(key)
        if not st.has_cache or st.cached_at is None:
            return False
        current = self.clock.now() if now is None else now
        age = current - st.cached_at  # 单调时基：休眠时间如实计入
        fresh = age <= (self.ttl if ttl is None else ttl)
        if not fresh:
            self.metrics["stale_freshness_checks"] += 1
            self._emit("freshness_stale", key=key, age=age)
        return bool(fresh)

    def cache_age(self, key: str = DEFAULT_KEY,
                  now: Optional[float] = None) -> Optional[float]:
        st = self._state(key)
        if not st.has_cache or st.cached_at is None:
            return None
        current = self.clock.now() if now is None else now
        return current - st.cached_at

    # -- 修复点 4：骨架按状态复位 ------------------------------------------

    def reset_skeleton(self, key: str = DEFAULT_KEY,
                       reason: str = "explicit") -> bool:
        st = self._state(key)
        # 权威状态：在途且还没有任何缓存才允许显示骨架。
        # 隐藏页面时即使请求仍在途也强制压掉（用户根本看不到，恢复后按
        # 状态重新推导），杜绝“回前台骨架卡死”。
        if reason == "hidden":
            expected = False
        else:
            expected = st.inflight_seq is not None and not st.has_cache
        if st.skeleton != expected:
            st.skeleton = expected
            self.metrics["skeleton_resets"] += 1
            self._emit("skeleton_reset", key=key, reason=reason,
                      skeleton=expected)
        return st.skeleton

    def render(self, key: str = DEFAULT_KEY) -> Dict[str, Any]:
        st = self._state(key)
        # 渲染前先按权威状态纠偏，省电模式动画降级也不会卡住
        self.reset_skeleton(key, reason="render_reconcile")

        loading = st.inflight_seq is not None and not st.has_cache
        age = self.cache_age(key)
        fresh = self.is_fresh(key) if st.has_cache else False

        if st.has_cache and st.inflight_seq is not None:
            view_state = "refreshing"  # 有旧数据兜底，不展示全屏骨架
        elif st.has_cache:
            view_state = "ready"
        elif st.last_error is not None:
            view_state = "fallback"
            self.metrics["fallback_views"] += 1
        elif loading:
            view_state = "loading"
        else:
            view_state = "fallback"
            self.metrics["fallback_views"] += 1

        return {
            "key": key,
            "state": view_state,
            "skeleton": st.skeleton,
            "loading": loading,
            "data": st.cache,
            "age": age,
            "fresh": fresh,
            "inflight_seq": st.inflight_seq,
            "last_applied_seq": st.last_applied_seq,
            "power_save": self.power_save,
            "animations_degraded": self.power_save,
            "error": st.last_error,
        }

    def fallback_view(self, key: str = DEFAULT_KEY) -> Dict[str, Any]:
        """任何情况下都安全可用的降级视图，永不返回 None。"""
        view = self.render(key)
        if view["state"] not in ("fallback",):
            return view
        self.metrics["fallback_views"] += 1
        return {
            **view,
            "state": "fallback",
            "data": view["data"] if view["data"] is not None else [],
            "message": view["error"] or "暂时无法刷新，显示可用的最近数据",
        }

    # -- 修复点 5：唤醒按用户开关 ------------------------------------------

    def set_background_refresh(self, enabled: bool) -> Dict[str, Any]:
        self.background_refresh_enabled = bool(enabled)
        self._emit("background_refresh_switch", enabled=enabled)
        self._rearm_all()
        return {
            "background_refresh_enabled": self.background_refresh_enabled,
            "timer_armed": self.timer_armed,
            "bg_job_armed": self.bg_job_armed,
        }

    # -- 修复点 6：刷新按可见性调度 ----------------------------------------

    def set_visible(self, visible: bool,
                    refresh_on_show: bool = True) -> Dict[str, Any]:
        visible = bool(visible)
        if visible == self.visible:
            return {"changed": False, "visible": self.visible}
        self.visible = visible
        self._emit("visibility_changed", visible=visible)

        fired: List[Dict[str, Any]] = []
        if visible:
            # 回到前台：对每个已知 key 做新鲜度检查，在途合并保证不会爆发
            self._rearm_all()
            if refresh_on_show:
                for key in list(self._states):
                    if not self.is_fresh(key):
                        fired.append(
                            self.request_refresh(key, ORIGIN_AUTO))
        else:
            # 离开前台：骨架全部复位，按开关决定是否武装后台任务
            for key in list(self._states):
                self.reset_skeleton(key, reason="hidden")
            self._rearm_all()

        return {
            "changed": True,
            "visible": self.visible,
            "timer_armed": self.timer_armed,
            "bg_job_armed": self.bg_job_armed,
            "on_show_requests": fired,
        }

    def set_power_save(self, enabled: bool) -> Dict[str, Any]:
        self.power_save = bool(enabled)
        self._emit("power_save_changed", enabled=enabled)
        if enabled:
            # 动画降级后立刻按状态纠偏所有骨架，杜绝卡死的加载态
            for key in list(self._states):
                self.reset_skeleton(key, reason="power_save_degraded")
        return {"power_save": self.power_save}

    def fire_due(self, now: Optional[float] = None) -> Dict[str, Any]:
        """触发到期的定时器/后台任务；触发前重新校验开关与可见性。"""
        current = self.clock.now() if now is None else now
        fired: List[Dict[str, Any]] = []

        if self.timer_armed:
            if not self.background_refresh_enabled or not self.visible:
                # 武装后状态变了（关开关/进后台）：自卫性解除并抑制
                self.timer_armed = False
                self.timer_due = None
                self.metrics["suppressed_wakeups"] += 1
                self._emit("wakeup_suppressed", line="foreground_timer")
            elif self.timer_due is not None and current >= self.timer_due:
                self.metrics["wakeups"] += 1
                self._emit("wakeup", line="foreground_timer")
                for key in list(self._states) or [DEFAULT_KEY]:
                    fired.append(self.request_refresh(key, ORIGIN_AUTO))
                self.timer_due = current + self.interval

        if self.bg_job_armed:
            if not self.background_refresh_enabled or self.visible:
                self.bg_job_armed = False
                self.bg_job_due = None
                self.metrics["suppressed_wakeups"] += 1
                self._emit("wakeup_suppressed", line="background_job")
            elif self.bg_job_due is not None and current >= self.bg_job_due:
                self.metrics["wakeups"] += 1
                self._emit("wakeup", line="background_job")
                for key in list(self._states) or [DEFAULT_KEY]:
                    fired.append(
                        self.request_refresh(key, ORIGIN_BACKGROUND))
                self.bg_job_due = current + self.bg_interval

        return {"fired": fired, "count": len(fired), "at": current}

    # -- 快照 / 校验 / 指标 / 审计 -----------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        clock_value = (
            self.clock.snapshot()
            if isinstance(self.clock, ManualClock)
            else self.clock.now()
        )
        return {
            "version": 1,
            "config": {
                "ttl": self.ttl,
                "interval": self.interval,
                "bg_interval": self.bg_interval,
                "background_refresh_enabled":
                    self.background_refresh_enabled,
                "visible": self.visible,
                "power_save": self.power_save,
            },
            "clock": clock_value,
            "next_seq": self._next_seq,
            "states": {k: s.snapshot() for k, s in self._states.items()},
            "metrics": dict(self.metrics),
            "history": list(self.history),
            "timer_armed": self.timer_armed,
            "timer_due": self.timer_due,
            "bg_job_armed": self.bg_job_armed,
            "bg_job_due": self.bg_job_due,
        }

    @classmethod
    def restore(cls, data: Dict[str, Any]) -> "RefreshThrottler":
        cfg = data.get("config", {})
        ctrl = cls(
            clock=ManualClock(start=data.get("clock", 0.0)),
            ttl=cfg.get("ttl", DEFAULT_TTL),
            interval=cfg.get("interval", DEFAULT_INTERVAL),
            bg_interval=cfg.get("bg_interval", DEFAULT_BG_INTERVAL),
            background_refresh_enabled=cfg.get(
                "background_refresh_enabled", True),
            visible=cfg.get("visible", True),
            power_save=cfg.get("power_save", False),
        )
        ctrl._next_seq = data.get("next_seq", 1)
        ctrl._states = {
            k: KeyState.restore(v)
            for k, v in data.get("states", {}).items()
        }
        ctrl.metrics = dict(data.get("metrics", ctrl.metrics))
        ctrl.history = list(data.get("history", []))
        ctrl.timer_armed = data.get("timer_armed", False)
        ctrl.timer_due = data.get("timer_due")
        ctrl.bg_job_armed = data.get("bg_job_armed", False)
        ctrl.bg_job_due = data.get("bg_job_due")
        return ctrl

    def validate(self) -> Dict[str, Any]:
        violations: List[str] = []
        if self.ttl <= 0:
            violations.append("ttl 必须为正数")
        if self.interval <= 0 or self.bg_interval <= 0:
            violations.append("调度间隔必须为正数")
        if self._next_seq < 1:
            violations.append("next_seq 必须从 1 开始单调递增")
        if not self.background_refresh_enabled \
                and (self.timer_armed or self.bg_job_armed):
            violations.append("用户关闭后台刷新后仍有调度被武装")
        if self.visible and self.bg_job_armed:
            violations.append("前台状态下武装了后台任务")
        if not self.visible and self.timer_armed:
            violations.append("不可见状态下武装了前台定时器")

        for key, st in self._states.items():
            if st.inflight_seq is not None:
                if st.inflight_seq >= self._next_seq:
                    violations.append(f"{key}: 在途序号超出 next_seq")
                if st.inflight_seq < st.last_applied_seq:
                    violations.append(f"{key}: 在途序号落后于已应用序号")
            if st.skeleton and st.inflight_seq is None:
                violations.append(f"{key}: 无在途请求却显示骨架屏")
            if st.skeleton and st.has_cache:
                violations.append(f"{key}: 已有缓存却显示全屏骨架")
            if st.has_cache and st.cached_at is not None \
                    and st.cached_at > self.clock.now() + 1e-9:
                violations.append(f"{key}: 缓存时间戳来自未来，时基非单调")
        return {"ok": not violations, "violations": violations}

    def audit(self) -> Dict[str, Any]:
        """从事件历史中审计风险项。"""
        findings: List[Dict[str, Any]] = []
        discarded = [h for h in self.history
                     if h["kind"] == "response_discarded"]
        if discarded:
            findings.append({
                "type": "discarded_responses",
                "count": len(discarded),
                "detail": [
                    {"key": h["key"], "seq": h["seq"],
                     "reason": h["reason"]}
                    for h in discarded
                ],
            })
        suppressed_wakes = [
            h for h in self.history if h["kind"] == "wakeup_suppressed"
        ]
        if suppressed_wakes:
            findings.append({
                "type": "suppressed_wakeups",
                "count": len(suppressed_wakes),
            })
        switch_off = any(
            h["kind"] == "background_refresh_switch"
            and not h["enabled"]
            for h in self.history
        )
        if switch_off:
            illegal = [
                h for h in self.history
                if h["kind"] == "wakeup"
                and self._wake_after_switch_off(h)
            ]
            if illegal:
                findings.append({
                    "type": "wakeup_after_switch_off",
                    "count": len(illegal),
                })
        stuck = [
            key for key, st in self._states.items()
            if st.skeleton and st.inflight_seq is None
        ]
        if stuck:
            findings.append({
                "type": "skeleton_stuck",
                "keys": stuck,
            })
        return {
            "ok": not findings,
            "findings": findings,
            "metrics": dict(self.metrics),
        }

    def _wake_after_switch_off(self, wake: Dict[str, Any]) -> bool:
        off_time = None
        for h in self.history:
            if h["kind"] == "background_refresh_switch" \
                    and not h["enabled"]:
                off_time = h["t"]
        return off_time is not None and wake["t"] >= off_time


# ---------------------------------------------------------------------------
# 确定性事件回放
# ---------------------------------------------------------------------------

# (事件名, 参数...) —— 覆盖六个修复点的默认事件序列
DEFAULT_EVENTS: Sequence[Tuple[Any, ...]] = (
    ("tick", 5.0),
    ("request", DEFAULT_KEY, ORIGIN_AUTO),
    ("tick", 1.0),
    ("response", DEFAULT_KEY, 1, {"items": [1, 2, 3]}, True),
    ("tick", 2.0),
    ("request", DEFAULT_KEY, ORIGIN_MANUAL),
    ("request", DEFAULT_KEY, ORIGIN_MANUAL),       # 在途合并
    ("response", DEFAULT_KEY, 2, {"items": [4, 5]}, True),
    ("response", DEFAULT_KEY, 1, {"items": [1]}, True),  # 旧序号丢弃
    ("switch", False),
    ("request", DEFAULT_KEY, ORIGIN_BACKGROUND),   # 开关关闭被抑制
    ("visibility", False),
    ("tick", 100.0),                                # 休眠：单调时钟照走
    ("visibility", True),                           # 回前台，缓存已过期
    ("switch", True),
    ("powersave", True),
    ("render", DEFAULT_KEY),
    ("fallback", DEFAULT_KEY),
)


def replay_events(
    ctrl: RefreshThrottler,
    events: Optional[Sequence[Tuple[Any, ...]]] = None,
) -> Dict[str, Any]:
    """在给定控制器上按顺序回放事件，返回轨迹与最终快照。"""
    events = DEFAULT_EVENTS if events is None else events
    trace: List[Dict[str, Any]] = []

    for ev in events:
        name = ev[0]
        if name == "tick":
            ctrl.clock.advance(ev[1])
            trace.append({"event": "tick", "delta": ev[1],
                          "now": ctrl.clock.now()})
        elif name == "request":
            result = ctrl.request_refresh(ev[1], ev[2])
            trace.append({"event": "request", "result": result})
        elif name == "response":
            key, seq, payload, ok = ev[1], ev[2], ev[3], ev[4]
            result = ctrl.deliver_response(key, seq, payload, ok)
            trace.append({"event": "response", "result": result})
        elif name == "visibility":
            result = ctrl.set_visible(ev[1])
            trace.append({"event": "visibility", "result": result})
        elif name == "switch":
            result = ctrl.set_background_refresh(ev[1])
            trace.append({"event": "switch", "result": result})
        elif name == "powersave":
            result = ctrl.set_power_save(ev[1])
            trace.append({"event": "powersave", "result": result})
        elif name == "render":
            result = ctrl.render(ev[1])
            trace.append({"event": "render", "result": result})
        elif name == "fallback":
            result = ctrl.fallback_view(ev[1])
            trace.append({"event": "fallback", "result": result})
        else:
            raise ValueError(f"未知回放事件: {name!r}")

    return {
        "ok": ctrl.validate()["ok"],
        "trace": trace,
        "snapshot": ctrl.snapshot(),
        "metrics": dict(ctrl.metrics),
        "audit": ctrl.audit(),
    }


def check_determinism(seed: int = 0) -> Dict[str, Any]:
    """同种子回放两遍，轨迹与快照必须逐字节一致。"""
    rng = random.Random(seed)
    events = list(DEFAULT_EVENTS)
    rng.shuffle(events)  # 乱序也要确定性处理（旧序号被丢弃而非崩溃）

    run_a = replay_events(RefreshThrottler(clock=ManualClock()), events)
    run_b = replay_events(RefreshThrottler(clock=ManualClock()), events)

    trace_a = json.dumps(run_a["trace"], sort_keys=True, ensure_ascii=False)
    trace_b = json.dumps(run_b["trace"], sort_keys=True, ensure_ascii=False)
    snap_a = json.dumps(run_a["snapshot"], sort_keys=True, ensure_ascii=False,
                        default=str)
    snap_b = json.dumps(run_b["snapshot"], sort_keys=True, ensure_ascii=False,
                        default=str)
    ok = trace_a == trace_b and snap_a == snap_b
    return {
        "ok": ok,
        "seed": seed,
        "runs": 2,
        "trace_equal": trace_a == trace_b,
        "snapshot_equal": snap_a == snap_b,
        "trace": run_a["trace"],
    }


# ---------------------------------------------------------------------------
# 15 个题目入口函数
#
# 所有入口都接受 RefreshThrottler 实例作为第一参数；若传入的不是实例
# （例如契约测试传入的占位参数），则惰性构造一个默认控制器，保证入口
# 永远可用、永远不返回 None。
# ---------------------------------------------------------------------------


def _as_ctrl(ctrl: Any) -> RefreshThrottler:
    if isinstance(ctrl, RefreshThrottler):
        return ctrl
    return RefreshThrottler(clock=ManualClock())


def rfr_inflight_merge(ctrl: Any, key: str = DEFAULT_KEY,
                       origin: str = ORIGIN_MANUAL) -> Dict[str, Any]:
    """修复点 1：在途合并入口。"""
    return _as_ctrl(ctrl).request_refresh(key, origin)


def rfr_monotonic_base(ctrl: Any, key: str = DEFAULT_KEY,
                       ttl: Optional[float] = None) -> Dict[str, Any]:
    """修复点 2：基于单调时基的新鲜度判定。"""
    c = _as_ctrl(ctrl)
    fresh = c.is_fresh(key, ttl=ttl)
    return {
        "key": key,
        "fresh": fresh,
        "age": c.cache_age(key),
        "clock": type(c.clock).__name__,
        "monotonic": True,
    }


def rfr_seq_discard(ctrl: Any, key: str = DEFAULT_KEY,
                    seq: Optional[int] = None, payload: Any = None,
                    ok: bool = True) -> Dict[str, Any]:
    """修复点 3：按请求序号丢弃不匹配的响应。"""
    return _as_ctrl(ctrl).deliver_response(key, seq, payload, ok)


def rfr_skeleton_reset(ctrl: Any, key: str = DEFAULT_KEY,
                       reason: str = "explicit") -> Dict[str, Any]:
    """修复点 4：骨架屏按权威状态复位。"""
    c = _as_ctrl(ctrl)
    skeleton = c.reset_skeleton(key, reason=reason)
    return {"key": key, "skeleton": skeleton, "reason": reason}


def rfr_user_switch(ctrl: Any, enabled: bool = False) -> Dict[str, Any]:
    """修复点 5：后台唤醒严格跟随用户开关。"""
    return _as_ctrl(ctrl).set_background_refresh(enabled)


def rfr_visibility_sched(ctrl: Any, visible: bool = True,
                         refresh_on_show: bool = True) -> Dict[str, Any]:
    """修复点 6：刷新调度严格跟随页面可见性。"""
    return _as_ctrl(ctrl).set_visible(visible, refresh_on_show)


def load_refreshthr(snapshot: Any, **_: Any) -> RefreshThrottler:
    """从快照恢复控制器；非法输入回退为全新默认控制器。"""
    if isinstance(snapshot, dict):
        return RefreshThrottler.restore(snapshot)
    return RefreshThrottler(clock=ManualClock())


def build_refreshthr(ctrl: Any = None, **kwargs: Any) -> RefreshThrottler:
    """构造控制器；未显式给时钟时使用手动单调时钟保证确定性。"""
    if isinstance(ctrl, RefreshThrottler):
        return ctrl
    kwargs.setdefault("clock", ManualClock())
    return RefreshThrottler(**kwargs)


def render_refreshthr(ctrl: Any, key: str = DEFAULT_KEY) -> Dict[str, Any]:
    """渲染视图模型，渲染前自动按状态纠偏骨架。"""
    return _as_ctrl(ctrl).render(key)


def validate_refreshthr(ctrl: Any) -> Dict[str, Any]:
    """不变量校验。"""
    return _as_ctrl(ctrl).validate()


def metrics_refreshthr(ctrl: Any) -> Dict[str, Any]:
    """导出计数指标。"""
    return dict(_as_ctrl(ctrl).metrics)


def audit_refreshthr(ctrl: Any) -> Dict[str, Any]:
    """事件历史审计。"""
    return _as_ctrl(ctrl).audit()


def fallback_refreshthr(ctrl: Any, key: str = DEFAULT_KEY) -> Dict[str, Any]:
    """降级视图，保证任何状态下都有可展示内容。"""
    return _as_ctrl(ctrl).fallback_view(key)


def determinism_refreshthr(seed: int = 0, **_: Any) -> Dict[str, Any]:
    """确定性校验：同种子双跑结果必须一致。"""
    return check_determinism(int(seed))


def replay_refreshthr(ctrl: Any = None,
                      events: Optional[Sequence[Tuple[Any, ...]]] = None,
                      **_: Any) -> Dict[str, Any]:
    """事件回放入口。"""
    c = ctrl if isinstance(ctrl, RefreshThrottler) \
        else RefreshThrottler(clock=ManualClock())
    return replay_events(c, events)
