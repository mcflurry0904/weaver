import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import Field

from ..models import Contract
from .models import MacroGoal, MacroStep


class Count(Contract):
    count: int = Field(default=3, ge=1, le=50, title="执行次数", strict=True)


class Browse(Count):
    engage: bool = Field(default=True, title="浏览后点按卡片")


class Contact(Contract):
    target: str = Field(min_length=1, max_length=64, pattern=r"\S", title="联系人")


class Message(Contact):
    text: str = Field(min_length=1, max_length=500, pattern=r"\S", title="消息内容")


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


def conversation(p: dict[str, Any]) -> list[MacroStep]:
    name = p["target"]
    actions = [("find", f"定位联系人 {name}")]
    if "text" in p:
        actions.extend([("compose", f"填写消息「{p['text']}」"), ("send", f"发送给 {name}")])
    else:
        actions.append(("like", f"点赞 {name} 的最新动态"))
    return [
        MacroStep(
            phase=phase, description="模拟 · " + desc, mock=True, risk=phase in ("send", "like")
        )
        for phase, desc in actions
    ]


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
    MacroSkill(
        "send_message",
        "发送消息 · 模拟",
        "magic_cloth",
        ("qq", "keyboard_dojo"),
        Message,
        conversation,
    ),
    MacroSkill(
        "like_latest_post", "点赞最新动态 · 模拟", "magic_cloth", ("qq",), Contact, conversation
    ),
]:
    registry.register(template)


class MacroParser(Protocol):
    """可注入基于 ArkClient 的实现，解析结果仍经过注册表校验。"""

    async def parse(self, text: str) -> MacroGoal: ...


class RuleParser:
    async def parse(self, text: str) -> MacroGoal:
        text = text.strip()
        if match := re.fullmatch(r"[对给](.+?)(?:打字)?发送[：:\-\s]+(.+)", text, re.S):
            return MacroGoal(
                skill="send_message", params=dict(target=match[1].strip(), text=match[2])
            )
        if match := re.fullmatch(r"(?:给)?(.+?)点赞(?:最新动态)?", text):
            return MacroGoal(skill="like_latest_post", params=dict(target=match[1]))
        if match := re.fullmatch(r"点赞(.+?)的最新动态", text):
            return MacroGoal(skill="like_latest_post", params=dict(target=match[1]))
        if text in {"重标定", "视觉重标定", "重新标定"}:
            return MacroGoal(skill="recalibrate_slot")
        if match := re.fullmatch(
            r"(?:点击|连击|靶心连击|浏览|上滑)\s*(?:靶心|信息流)?\s*(\d+)\s*(?:次|屏)?(?:靶心|并互动)?",
            text,
        ):
            return MacroGoal(
                skill="feed_browse_engage" if text.startswith(("浏览", "上滑")) else "target_burst",
                params=dict(count=int(match[1])),
            )
        raise ValueError("无法识别指令，请检查格式或选择模板")
