from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from ..cloths.models import Skill, check_params
from ..models import Contract
from .models import MacroGoal, MacroStep


class Count(Contract):
    count: int = Field(default=3, ge=1, le=50, title="执行次数", strict=True)


class Browse(Count):
    engage: bool = Field(default=True, title="浏览后点按卡片")


class Explore(Contract):
    steps: int = Field(default=3, ge=1, le=20, title="探索步数", strict=True)
    goal: str = Field(default="", max_length=120, title="玩法目标（可选）")


@dataclass(frozen=True)
class MacroSkill:
    skill: str
    label: str
    target_kind: str
    cartridges: tuple[str, ...]
    schema: type[Contract]
    expand: Callable[[dict[str, Any]], list[MacroStep]]

    def matches(self, kind: str | None, cartridge: str | None) -> bool:
        return (not kind or self.target_kind == kind) and (
            not cartridge or not self.cartridges or cartridge in self.cartridges
        )

    def template(self) -> dict[str, Any]:
        return dict(
            skill=self.skill,
            label=self.label,
            target_kind=self.target_kind,
            cartridge_ids=self.cartridges,
            parameters=self.schema.model_json_schema(),
        )


def burst(p: dict[str, Any]) -> list[MacroStep]:
    return [
        MacroStep(
            phase="tap", description=f"点击靶心并核验计数 · 第 {i + 1} 次", policy="target_grid"
        )
        for i in range(p["count"])
    ]


def browse(p: dict[str, Any]) -> list[MacroStep]:
    steps = [
        MacroStep(
            phase="swipe", description=f"上滑并核验卡片位移 · 第 {i + 1} 屏", policy="feed_scroll"
        )
        for i in range(p["count"])
    ]
    if p["engage"]:
        steps.append(
            MacroStep(
                phase="engage",
                description="点按可见卡片并核验变化",
                policy="feed_scroll",
                risk=True,
            )
        )
    return steps


class Registry:
    def __init__(self) -> None:
        self.skills: dict[str, MacroSkill] = {}

    def register(self, skill: MacroSkill) -> None:
        if skill.skill in self.skills:
            raise ValueError("宏技能重复")
        self.skills[skill.skill] = skill

    def validate(
        self, goal: MacroGoal, kind: str | None = None, cartridge: str | None = None
    ) -> MacroSkill:
        skill = self.skills.get(goal.skill)
        if not skill or not skill.matches(kind, cartridge):
            raise ValueError("该机位档案不支持此宏")
        goal.params = skill.schema.model_validate(goal.params).model_dump()
        return skill


registry = Registry()
for template in [
    MacroSkill("target_burst", "靶心连击", "web_mock", ("target_grid",), Count, burst),
    MacroSkill(
        "feed_browse_engage", "信息流浏览互动", "web_mock", ("feed_scroll",), Browse, browse
    ),
    MacroSkill(
        "recalibrate_slot",
        "视觉重标定",
        "web_mock",
        (),
        Contract,
        lambda p: [MacroStep(phase="recalibrate", description="检查四角并提交标定", risk=True)],
    ),
]:
    registry.register(template)


# 目录只声明能力和入参。实际动作由本地已知的视觉策略决定，不能执行服务下发的指令。
TAP_SKILLS = {"play_whack", "target_burst"}
CARD_SWIPE_SKILLS = {"swipe_cards"}
FEED_SKILLS = {"browse_feed", "feed_browse_engage"}
DRAW_SKILLS = {"draw_canvas"}
QQ_SKILLS = {"send_message", "like_latest_post"}
VISUAL_SKILLS = TAP_SKILLS | CARD_SWIPE_SKILLS | FEED_SKILLS | DRAW_SKILLS | QQ_SKILLS


def explore_template() -> dict[str, Any]:
    return dict(
        skill="cloth_explore",
        label="自由探索互动",
        target_kind="magic_cloth",
        cartridge_ids=(),
        parameters=Explore.model_json_schema(),
    )


def explore_cloth(
    params: dict[str, Any], *, cloth_id: str = "", route: str = ""
) -> list[MacroStep]:
    opts = Explore.model_validate(params)
    goal_text = opts.goal.strip() or f"探索魔法布「{cloth_id or '当前载体'}」页面中的可交互控件"
    return [
        MacroStep(
            phase="vision_act",
            description=f"自由探索互动 · {i + 1}/{opts.steps} · {goal_text}",
            policy="feed_scroll",
            step_params={
                "action_hint": "auto",
                "goal_text": goal_text,
                "cloth_id": cloth_id,
                "route": route,
                "step_index": i,
            },
        )
        for i in range(opts.steps)
    ]


def cloth_steps(
    skill: Skill, goal: MacroGoal, *, cloth_id: str = "", route: str = ""
) -> list[MacroStep]:
    check_params(skill.parameters, goal.params)
    params = goal.params
    if skill.skill == "play_whack":
        count = Count(count=params.get("rounds", params.get("count", 1))).count
        steps = [
            MacroStep(
                phase="whack",
                description=f"识别并点击目标 · 第 {i + 1} 轮",
                policy="target_grid",
                step_params={"step_index": i, "cloth_id": cloth_id, "route": route},
            )
            for i in range(count)
        ]
    elif skill.skill in TAP_SKILLS:
        count = Count(count=params.get("rounds", params.get("count", 1))).count
        steps = burst({"count": count})
    elif skill.skill in CARD_SWIPE_SKILLS:
        count = Count(count=params.get("count", 1)).count
        steps = [
            MacroStep(
                phase="swipe_card",
                description=f"滑动卡片并核验变化 · 第 {i + 1} 次",
                policy="feed_scroll",
                step_params={
                    "direction": "auto",
                    "step_index": i,
                    "cloth_id": cloth_id,
                    "route": route,
                },
            )
            for i in range(count)
        ]
    elif skill.skill in FEED_SKILLS:
        options = Browse(
            count=params.get("count", 1),
            engage=params.get("engage", True),
        )
        steps = browse(options.model_dump())
    elif skill.skill in DRAW_SKILLS:
        strokes = int(params.get("strokes", 1))
        if not 1 <= strokes <= 50:
            raise ValueError("strokes 必须在 1 至 50 之间")
        steps = [
            MacroStep(
                phase="draw_canvas",
                description=f"绘制轨迹并核验画布变化 · 第 {i + 1} 笔",
                policy="feed_scroll",
                step_params={"step_index": i, "cloth_id": cloth_id, "route": route},
            )
            for i in range(strokes)
        ]
    elif skill.skill == "send_message":
        target = str(params["target"]).strip()
        text = str(params["text"]).strip()
        steps = [
            MacroStep(
                phase="vision_act",
                description=f"定位联系人/会话「{target}」",
                policy="feed_scroll",
                step_params={
                    "action_hint": "tap",
                    "target": target,
                    "text": text,
                    "goal_text": (
                        f"若当前为消息列表，优先点击首条会话/群聊（如「{target}」或顶置群聊）进入聊天页，避开顶部搜索框；"
                        "若已在聊天页，优先点击底部工具栏笑脸表情图标（约 x=0.73, y=0.94）打开贴纸抽屉，避开静态气泡与文本框"
                    ),
                    "cloth_id": cloth_id,
                    "route": route,
                    "step_index": 0,
                },
            ),
            MacroStep(
                phase="vision_act",
                description=f"触发发送或回复「{text}」",
                policy="feed_scroll",
                risk=True,
                step_params={
                    "action_hint": "tap",
                    "target": target,
                    "text": text,
                    "goal_text": (
                        f"若贴纸抽屉已打开则点击任意表情贴纸发出；若在聊天页且未打开抽屉则点击底栏笑脸表情图标打开贴纸抽屉；"
                        f"若存在弹窗则点击取消/关闭；否则向「{target}」发送「{text}」"
                    ),
                    "cloth_id": cloth_id,
                    "route": route,
                    "step_index": 1,
                },
            ),
        ]
    elif skill.skill == "like_latest_post":
        target = str(params["target"]).strip()
        steps = [
            MacroStep(
                phase="swipe_card",
                description=f"浏览动态查找「{target}」",
                policy="feed_scroll",
                step_params={"direction": "up", "target": target, "step_index": 0},
            ),
            MacroStep(
                phase="vision_act",
                description=f"点赞「{target}」最新动态",
                policy="feed_scroll",
                risk=True,
                step_params={
                    "action_hint": "tap",
                    "target": target,
                    "goal_text": f"在画面中定位「{target}」的最新动态卡片或点赞按钮并点击",
                    "cloth_id": cloth_id,
                    "route": route,
                    "step_index": 1,
                },
            ),
        ]
    else:
        raise ValueError("该技能尚未装配本地视觉策略")
    for i, step in enumerate(steps, 1):
        step.description = f"{skill.label} · {i}/{len(steps)} · {step.description}"
    return steps
