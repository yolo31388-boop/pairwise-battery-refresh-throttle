"""六个修复点的行为测试 + 通用入口测试。

这些用例模拟真实场景（省电模式、休眠、乱序响应、用户开关、前后台切换），
时钟全部用 ManualClock 手动推进，结果完全确定。
"""

import pytest

from mobile.refreshthr import (
    DEFAULT_KEY,
    ManualClock,
    ORIGIN_AUTO,
    ORIGIN_BACKGROUND,
    ORIGIN_MANUAL,
    RefreshThrottler,
    audit_refreshthr,
    build_refreshthr,
    check_determinism,
    determinism_refreshthr,
    fallback_refreshthr,
    load_refreshthr,
    metrics_refreshthr,
    replay_refreshthr,
    render_refreshthr,
    rfr_inflight_merge,
    rfr_monotonic_base,
    rfr_seq_discard,
    rfr_skeleton_reset,
    rfr_user_switch,
    rfr_visibility_sched,
    validate_refreshthr,
)


def make(**kw):
    kw.setdefault("clock", ManualClock())
    return RefreshThrottler(**kw)


# -- 修复点 1：请求按在途合并 -----------------------------------------------


def test_inflight_merge_collapses_burst():
    """回前台十几个触发同时到来，只能发出一个实际请求。"""
    c = make()
    first = c.request_refresh("list", ORIGIN_MANUAL)
    assert first["action"] == "fired"
    assert first["seq"] == 1

    results = [c.request_refresh("list", ORIGIN_AUTO) for _ in range(12)]
    assert all(r["action"] == "merged" for r in results)
    assert all(r["seq"] == 1 for r in results)
    assert c.metrics["requests_fired"] == 1
    assert c.metrics["requests_merged"] == 12

    # 不同 key 互不影响，各自独立在途
    other = c.request_refresh("other", ORIGIN_MANUAL)
    assert other["action"] == "fired" and other["seq"] == 2

    # 响应落地后才允许下一个真实请求
    c.deliver_response("list", seq=1, payload=["a"])
    again = c.request_refresh("list", ORIGIN_MANUAL)
    assert again["action"] == "fired" and again["seq"] == 3


def test_manual_refresh_always_allowed_even_when_switch_off():
    c = make(background_refresh_enabled=False)
    r = c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    assert r["action"] == "fired"


# -- 修复点 2：新鲜度按单调时基 ---------------------------------------------


def test_freshness_uses_monotonic_base_survives_sleep():
    """休眠期间时钟如实前进，恢复后缓存必然过期。"""
    c = make(ttl=30.0)
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload={"items": []})
    assert c.is_fresh(DEFAULT_KEY) is True

    # 模拟设备休眠 1 小时（墙钟停走无所谓，单调时钟照走）
    c.clock.advance(3600.0)
    assert c.is_fresh(DEFAULT_KEY) is False
    assert c.cache_age(DEFAULT_KEY) == pytest.approx(3600.0)


def test_monotonic_clock_cannot_go_backwards():
    clk = ManualClock(100.0)
    with pytest.raises(ValueError):
        clk.advance(-1.0)
    clk.advance(5.0)
    assert clk.now() == 105.0


def test_monotonic_base_wrapper_reports_monotonic():
    c = make()
    info = rfr_monotonic_base(c, DEFAULT_KEY)
    assert info["monotonic"] is True and info["fresh"] is False


# -- 修复点 3：响应按请求序号丢弃 -------------------------------------------


def test_out_of_order_responses_old_data_never_overwrites_new():
    """下拉刷新与自动刷新并发，旧响应后到也不能覆盖新数据。"""
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_AUTO)       # seq 1
    c.deliver_response(DEFAULT_KEY, seq=1, payload="old")

    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)     # seq 2
    c.deliver_response(DEFAULT_KEY, seq=2, payload="new")
    assert c.render(DEFAULT_KEY)["data"] == "new"

    # seq 1 的迟到响应必须被丢弃，数据保持 "new"
    late = c.deliver_response(DEFAULT_KEY, seq=1, payload="older")
    assert late["action"] == "discarded"
    assert late["reason"] == "stale_seq"
    assert c.render(DEFAULT_KEY)["data"] == "new"
    assert c.metrics["responses_discarded"] >= 1


def test_unknown_seq_and_no_inflight_discarded():
    c = make()
    r = c.deliver_response(DEFAULT_KEY, seq=99, payload="x")
    assert r["action"] == "discarded" and r["reason"] == "no_inflight"

    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)     # seq 1
    r = c.deliver_response(DEFAULT_KEY, seq=5, payload="x")
    assert r["action"] == "discarded" and r["reason"] == "unknown_seq"
    # 在途请求仍然有效
    assert c._states[DEFAULT_KEY].inflight_seq == 1


def test_error_response_does_not_wipe_cache():
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload="keep")
    c.request_refresh(DEFAULT_KEY, ORIGIN_AUTO)       # seq 2
    res = c.deliver_response(DEFAULT_KEY, seq=2, payload="boom", ok=False)
    assert res["action"] == "error"
    assert c.render(DEFAULT_KEY)["data"] == "keep"


# -- 修复点 4：骨架按状态复位 ------------------------------------------------


def test_skeleton_resets_after_response_even_in_power_save():
    """省电模式动画降级，骨架也不能永久停在加载态。"""
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    st = c._states[DEFAULT_KEY]
    assert st.skeleton is True

    c.set_power_save(True)  # 动画降级
    c.deliver_response(DEFAULT_KEY, seq=1, payload=["x"])
    assert st.skeleton is False
    view = c.render(DEFAULT_KEY)
    assert view["state"] == "ready" and view["skeleton"] is False


def test_skeleton_never_shown_when_cache_exists():
    """有旧数据时刷新只显示 refreshing，不出现全屏骨架。"""
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload=["old"])
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    view = c.render(DEFAULT_KEY)
    assert view["skeleton"] is False
    assert view["state"] == "refreshing"


def test_skeleton_force_reconcile_if_stuck():
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    assert rfr_skeleton_reset(c, DEFAULT_KEY)["skeleton"] is True
    # 模拟外部异常把骨架标志拨歪
    c._states[DEFAULT_KEY].skeleton = True
    c._states[DEFAULT_KEY].inflight_seq = None
    assert rfr_skeleton_reset(c, DEFAULT_KEY)["skeleton"] is False
    assert c.validate()["ok"] is True


def test_hiding_screen_resets_skeleton():
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.set_visible(False)
    assert c._states[DEFAULT_KEY].skeleton is False


# -- 修复点 5：唤醒按用户开关 ------------------------------------------------


def test_switch_off_disarms_all_wakeups():
    c = make()
    assert c.timer_armed is True
    info = rfr_user_switch(c, False)
    assert info["timer_armed"] is False and info["bg_job_armed"] is False

    # 后台任务请求被直接抑制
    r = c.request_refresh(DEFAULT_KEY, ORIGIN_BACKGROUND)
    assert r["action"] == "suppressed"
    assert r["reason"] == "background_refresh_disabled"

    # 时间再怎么推进，fire_due 都不会产生请求或唤醒
    c.clock.advance(10_000.0)
    out = c.fire_due()
    assert out["count"] == 0
    assert c.metrics["wakeups"] == 0
    assert c.validate()["ok"] is True


def test_switch_back_on_rearms_only_when_visible():
    c = make()
    c.set_background_refresh(False)
    c.set_background_refresh(True)
    assert c.timer_armed is True and c.bg_job_armed is False

    c.set_visible(False)
    c.set_background_refresh(False)
    assert c.bg_job_armed is False
    c.set_background_refresh(True)
    assert c.bg_job_armed is True and c.timer_armed is False


def test_suppressed_wakeup_when_state_changes_after_arming():
    c = make()
    c.set_visible(False)  # 武装后台任务
    c.set_background_refresh(False)  # 武装后关开关
    out = c.fire_due()
    assert out["count"] == 0
    assert c.metrics["suppressed_wakeups"] >= 1


# -- 修复点 6：刷新按可见性调度 ----------------------------------------------


def test_timer_only_runs_while_visible():
    c = make(interval=10.0)
    c.set_visible(False)
    assert c.timer_armed is False and c.bg_job_armed is True
    c.clock.advance(50.0)
    out = c.fire_due()
    # 不可见时没有任何 auto 前台请求被发出
    assert all(
        r["origin"] != ORIGIN_AUTO for r in out["fired"]
    ) or out["count"] == 0


def test_return_to_foreground_refreshes_stale_cache_with_merge():
    """回前台：休眠致缓存过期 -> 自动刷新一次；重复触发被合并。"""
    c = make(ttl=30.0, interval=60.0)
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload="v1")

    c.set_visible(False)
    c.clock.advance(600.0)  # 后台休眠
    result = c.set_visible(True)
    assert result["changed"] is True
    origins = [r.get("origin") for r in result["on_show_requests"]]
    assert ORIGIN_AUTO in origins
    assert c.metrics["requests_fired"] == 2  # 初次手动 + 回前台自动


def test_return_foreground_fresh_cache_no_refresh():
    c = make(ttl=300.0)
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload="v1")
    c.set_visible(False)
    c.clock.advance(1.0)
    result = c.set_visible(True)
    assert result["on_show_requests"] == []


def test_background_request_blocked_when_visible():
    c = make()
    r = c.request_refresh(DEFAULT_KEY, ORIGIN_BACKGROUND)
    assert r["action"] == "suppressed"


def test_visibility_wrapper():
    c = make()
    out = rfr_visibility_sched(c, False)
    assert out["visible"] is False and out["timer_armed"] is False


# -- 通用入口：快照/恢复/渲染/校验/指标/审计/降级/确定性/回放 ----------------


def test_snapshot_restore_roundtrip():
    c = make(ttl=42.0)
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload=["snap"])
    snap = c.snapshot()

    restored = load_refreshthr(snap)
    assert restored.ttl == 42.0
    assert restored.render(DEFAULT_KEY)["data"] == ["snap"]
    assert restored.validate()["ok"] is True

    # 非法输入回退为可用的默认控制器
    assert load_refreshthr(None).validate()["ok"] is True


def test_build_entrypoint():
    c = build_refreshthr(ttl=10.0)
    assert isinstance(c, RefreshThrottler) and c.ttl == 10.0
    assert build_refreshthr(c) is c  # 传入实例则原样返回


def test_render_validate_metrics_pipeline():
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    view = render_refreshthr(c, DEFAULT_KEY)
    assert view["state"] == "loading" and view["skeleton"] is True
    c.deliver_response(DEFAULT_KEY, seq=1, payload=["ok"])
    assert render_refreshthr(c, DEFAULT_KEY)["state"] == "ready"
    assert validate_refreshthr(c)["ok"] is True
    m = metrics_refreshthr(c)
    assert m["requests_fired"] == 1 and m["responses_applied"] == 1


def test_fallback_view_always_renderable():
    c = make()
    view = fallback_refreshthr(c, DEFAULT_KEY)
    assert view is not None and view["state"] == "fallback"
    assert view["data"] == []  # 空数据兜底而非 None


def test_audit_flags_discards_and_switch_violations():
    c = make()
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=1, payload="v1")
    c.request_refresh(DEFAULT_KEY, ORIGIN_MANUAL)
    c.deliver_response(DEFAULT_KEY, seq=2, payload="v2")
    c.deliver_response(DEFAULT_KEY, seq=1, payload="old")  # 丢弃
    audit = audit_refreshthr(c)
    kinds = {f["type"] for f in audit["findings"]}
    assert "discarded_responses" in kinds


def test_determinism_twin_runs_identical():
    result = check_determinism(seed=7)
    assert result["ok"] is True
    assert determinism_refreshthr(7)["ok"] is True


def test_full_replay_scenario_passes_all_invariants():
    c = make()
    report = replay_refreshthr(c)
    assert report["ok"] is True
    # 审计如实地把“旧响应丢弃”报告出来——这正是序号机制在工作，
    # 但不允许出现“关开关后唤醒”或“骨架卡死”这类真正的违规
    audit_types = {f["type"] for f in report["audit"]["findings"]}
    assert "discarded_responses" in audit_types
    assert "wakeup_after_switch_off" not in audit_types
    assert "skeleton_stuck" not in audit_types
    # 默认场景里包含一次合并、一次旧序号丢弃
    assert report["metrics"]["requests_merged"] >= 1
    assert report["metrics"]["responses_discarded"] >= 1
    assert validate_refreshthr(c)["ok"] is True


def test_contract_style_placeholder_args_still_work():
    """保留原契约测试的调用方式：占位参数也能跑通且不返回 None。"""
    for fn in (
        rfr_inflight_merge, rfr_monotonic_base, rfr_seq_discard,
        rfr_skeleton_reset, rfr_user_switch, rfr_visibility_sched,
        render_refreshthr, validate_refreshthr, metrics_refreshthr,
        audit_refreshthr, fallback_refreshthr, determinism_refreshthr,
        replay_refreshthr, load_refreshthr, build_refreshthr,
    ):
        assert fn(1) is not None
