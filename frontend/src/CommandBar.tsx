import { useEffect, useMemo, useRef, useState } from "react";
import { Button, Input, InputNumber, Select, Switch, Tag } from "antd";
import type { InputRef } from "antd";
import {
  AimOutlined,
  CheckOutlined,
  CloseOutlined,
  EnterOutlined,
  MobileOutlined,
  PauseCircleOutlined,
  PartitionOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  ScanOutlined,
  SearchOutlined,
  SlidersOutlined,
  SwapOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  cartridge,
  label,
  type MissionSpec,
  type Mode,
  type ParseResult,
  type Slot,
  type Snapshot,
  type Template,
} from "./services/types";

type CommandItem = {
  id: string;
  group: "动作" | "指令模板" | "机位";
  title: string;
  hint: string;
  icon: JSX.Element;
  disabled?: boolean;
  onSelect: () => void;
};

type Draft = {
  template: Template;
  slot: Slot;
  params: Record<string, string | number | boolean>;
  executionMode?: Mode | null;
};

export function CommandBar({
  state,
  root,
  selected,
  disabled,
  focus,
  openQueue,
  openSwimlane,
  openTuning,
}: {
  state: Snapshot;
  root: string;
  selected?: Slot;
  disabled: boolean;
  focus: (id: string) => void;
  openQueue: () => void;
  openSwimlane: () => void;
  openTuning?: () => void;
}) {
  const inputRef = useRef<InputRef>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [missionDraft, setMissionDraft] = useState<MissionSpec | null>(null);
  const [parsing, setParsing] = useState(false);
  const [parseError, setParseError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [templates, setTemplates] = useState<Template[]>([]);
  const send = useCommand();

  const slotQuery = useMemo(() => {
    if (!selected) return "";
    const profile: Record<string, string> = {
      target_kind: selected.target_kind,
      cartridge_id: selected.cartridge_id,
    };
    if (selected.cloth_provider_id)
      profile.provider_id = selected.cloth_provider_id;
    return new URLSearchParams(profile).toString();
  }, [
    selected?.slot_id,
    selected?.target_kind,
    selected?.cartridge_id,
    selected?.cloth_provider_id,
  ]);

  useEffect(() => {
    setTemplates([]);
  }, [slotQuery]);

  useEffect(() => {
    if (!open || !slotQuery) return;
    let alive = true;
    request<Template[]>("/macros/catalog?" + slotQuery)
      .then((list) => {
        if (alive) setTemplates(list);
      })
      .catch(() => {
        if (alive) setTemplates([]);
      });
    return () => {
      alive = false;
    };
  }, [open, slotQuery]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        inputRef.current?.focus();
        setOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    if (!open && !draft && !missionDraft && !parseError) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Element | null;
      if (
        !wrapRef.current?.contains(target) &&
        !target?.closest(".ant-select-dropdown")
      ) {
        setOpen(false);
        setDraft(null);
        setMissionDraft(null);
        setParseError("");
      }
    };
    document.addEventListener("pointerdown", onDown);
    return () => document.removeEventListener("pointerdown", onDown);
  }, [open, draft, missionDraft, parseError]);

  const items = useMemo<CommandItem[]>(() => {
    const list: CommandItem[] = [];
    const slotPath = selected ? `${root}/slots/${selected.slot_id}` : "";
    const ready = state.rack.ready;
    list.push(
      {
        id: "panorama",
        group: "动作",
        title: "全景台面",
        hint: "高空哨兵视图",
        icon: <RadarChartOutlined />,
        onSelect: () => {
          focus("");
          setOpen(false);
        },
      },
      {
        id: "sweep",
        group: "动作",
        title: "避障巡检",
        hint: "归位拍全景",
        icon: <ScanOutlined />,
        disabled: disabled || !ready,
        onSelect: () => {
          setOpen(false);
          void send(root + "/sentry/sweep", {});
        },
      },
      {
        id: "queue",
        group: "动作",
        title: "打开任务队列",
        hint: `${state.macros.length} 项`,
        icon: <UnorderedListOutlined />,
        onSelect: () => {
          setOpen(false);
          openQueue();
        },
      },
      {
        id: "swimlane",
        group: "动作",
        title: "打开多机时间泳道",
        hint: "近 5 分钟",
        icon: <PartitionOutlined />,
        onSelect: () => {
          setOpen(false);
          openSwimlane();
        },
      },
      ...(state.tuning?.arena_configured && openTuning
        ? [
            {
              id: "tuning",
              group: "动作" as const,
              title: "打开闭环调优",
              hint: "参数实验与回滚",
              icon: <SlidersOutlined />,
              onSelect: () => {
                setOpen(false);
                openTuning();
              },
            },
          ]
        : []),
      {
        id: "mode-toggle",
        group: "动作",
        title: state.rack.auto_cruise_enabled ? "切换到待命" : "切换到巡航",
        hint: "整柜模式",
        icon: <SwapOutlined />,
        disabled: disabled || (!state.rack.auto_cruise_enabled && !ready),
        onSelect: () => {
          setOpen(false);
          void send(root + "/mode", {
            mode: state.rack.auto_cruise_enabled ? "standby" : "cruise",
          });
        },
      },
    );
    if (selected) {
      list.push({
        id: "slot-pause",
        group: "动作",
        title: selected.paused
          ? `恢复 ${label(selected)}`
          : `暂停 ${label(selected)}`,
        hint: "当前机位",
        icon: selected.paused ? (
          <PlayCircleOutlined />
        ) : (
          <PauseCircleOutlined />
        ),
        disabled,
        onSelect: () => {
          setOpen(false);
          void send(slotPath + (selected.paused ? "/resume" : "/pause"));
        },
      });
      for (const tpl of templates) {
        const defaults: Record<string, string | number | boolean> = {};
        for (const [k, f] of Object.entries(tpl.parameters.properties ?? {})) {
          if (f.default !== undefined) defaults[k] = f.default;
          else if (f.type === "integer" || f.type === "number")
            defaults[k] = f.minimum ?? 1;
          else if (f.type === "boolean") defaults[k] = false;
          else defaults[k] = "";
        }
        list.push({
          id: "tpl-" + tpl.skill,
          group: "指令模板",
          title: `${tpl.label}`,
          hint: tpl.unavailable_reason
            ? "未装配"
            : `${label(selected)} · 就地确认`,
          icon:
            tpl.skill === "recalibrate_slot" ? (
              <AimOutlined />
            ) : (
              <PlayCircleOutlined />
            ),
          disabled:
            !!tpl.unavailable_reason ||
            disabled ||
            !ready ||
            selected.paused ||
            selected.hot,
          onSelect: () => {
            setDraft({ template: tpl, slot: selected, params: defaults });
            setOpen(false);
          },
        });
      }
    }
    for (const s of state.slots) {
      list.push({
        id: "slot-" + s.slot_id,
        group: "机位",
        title: label(s),
        hint: `${cartridge(s)} · ${s.battery_pct ?? "—"}%`,
        icon: <MobileOutlined />,
        onSelect: () => {
          focus(s.slot_id);
          setOpen(false);
        },
      });
    }
    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (i) =>
        i.title.toLowerCase().includes(q) ||
        i.hint.toLowerCase().includes(q) ||
        i.id.toLowerCase().includes(q),
    );
  }, [
    state,
    selected,
    templates,
    query,
    root,
    disabled,
    focus,
    openQueue,
    openSwimlane,
    send,
  ]);

  useEffect(() => {
    setActive(0);
  }, [query, open]);

  const parseNaturalLanguage = async () => {
    const text = query.trim();
    if (!text || parsing) return;
    setParsing(true);
    setParseError("");
    setDraft(null);
    setMissionDraft(null);
    setOpen(false);
    try {
      const res = await request<ParseResult>(`${root}/brain/parse`, {
        text,
        default_slot_id: selected?.slot_id ?? null,
      });
      if (res.kind === "macro" && res.macro) {
        const target =
          state.slots.find((s) => s.slot_id === res.macro!.slot_id) ?? selected;
        if (!target) {
          setParseError("未找到目标机位");
          return;
        }
        let catalog = target.slot_id === selected?.slot_id ? templates : [];
        if (!catalog.length) {
          const profile: Record<string, string> = {
            target_kind: target.target_kind,
            cartridge_id: target.cartridge_id,
          };
          if (target.cloth_provider_id)
            profile.provider_id = target.cloth_provider_id;
          try {
            catalog = await request<Template[]>(
              "/macros/catalog?" + new URLSearchParams(profile).toString(),
            );
            if (target.slot_id === selected?.slot_id) setTemplates(catalog);
          } catch {
            catalog = [];
          }
        }
        const tpl =
          catalog.find((t) => t.skill === res.macro!.skill) ?? {
            skill: res.macro.skill,
            label: res.macro.summary || res.macro.skill,
            parameters: { properties: {} },
          };
        setDraft({
          template: tpl,
          slot: target,
          params: res.macro.params,
          executionMode: res.macro.execution_mode ?? null,
        });
      } else if (res.kind === "mission" && res.mission) {
        setMissionDraft(res.mission.spec);
      } else {
        setParseError("解析结果不完整");
      }
    } catch (e) {
      setParseError((e as Error).message || "指令解析失败");
    } finally {
      setParsing(false);
    }
  };

  const confirmDraft = async () => {
    if (!draft || submitting) return;
    setSubmitting(true);
    const payload: {
      skill: string;
      params: Record<string, string | number | boolean>;
      execution_mode?: Mode;
    } = { skill: draft.template.skill, params: draft.params };
    if (draft.executionMode) payload.execution_mode = draft.executionMode;
    const res = await send(
      `${root}/slots/${draft.slot.slot_id}/macros`,
      payload,
      "POST",
    );
    setSubmitting(false);
    if (res) {
      setDraft(null);
      setQuery("");
    }
  };

  const confirmMission = async () => {
    if (!missionDraft || submitting || !missionDraft.title.trim()) return;
    setSubmitting(true);
    const res = await send(`${root}/missions`, missionDraft, "POST");
    setSubmitting(false);
    if (res) {
      setMissionDraft(null);
      setQuery("");
    }
  };

  const groups: CommandItem["group"][] = ["指令模板", "动作", "机位"];
  const selectable = items;
  const trimmed = query.trim();
  const isShortLocalMatch =
    !trimmed ||
    trimmed.length <= 4 ||
    selectable.some(
      (i) =>
        i.id === "slot-" + trimmed ||
        i.title.toLowerCase() === trimmed.toLowerCase(),
    );
  const preferNaturalLanguage = Boolean(trimmed && (!isShortLocalMatch || !selectable.length));

  return (
    <div className="cmdWrap" ref={wrapRef}>
      <Input
        ref={inputRef}
        data-testid="command-input"
        aria-label="命令与跳转"
        prefix={<SearchOutlined className="cmdIcon" />}
        suffix={
          query.trim() ? (
            <Button
              size="small"
              type="text"
              data-testid="command-parse-btn"
              aria-label="解析指令"
              loading={parsing}
              icon={<EnterOutlined />}
              onClick={() => void parseNaturalLanguage()}
            />
          ) : (
            <kbd className="cmdKey">Ctrl K</kbd>
          )
        }
        placeholder="输入机位、指令或任务…"
        value={query}
        allowClear
        onFocus={() => {
          setOpen(true);
        }}
        onChange={(e) => {
          setQuery(e.target.value);
          setOpen(true);
          setDraft(null);
          setMissionDraft(null);
          setParseError("");
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            setOpen(false);
            setDraft(null);
            setMissionDraft(null);
            setParseError("");
            inputRef.current?.blur();
            return;
          }
          if (draft && e.key === "Enter") {
            if (e.nativeEvent.isComposing) return;
            e.preventDefault();
            void confirmDraft();
            return;
          }
          if (missionDraft && e.key === "Enter") {
            if (e.nativeEvent.isComposing) return;
            e.preventDefault();
            void confirmMission();
            return;
          }
          if (!open || preferNaturalLanguage || !selectable.length) {
            if (e.key === "Enter" && trimmed) {
              e.preventDefault();
              void parseNaturalLanguage();
            }
            return;
          }
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setActive((i) => (i + 1) % selectable.length);
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActive((i) => (i - 1 + selectable.length) % selectable.length);
          } else if (e.key === "Enter") {
            e.preventDefault();
            const chosen = selectable[active];
            if (chosen && !chosen.disabled) chosen.onSelect();
          }
        }}
      />
      {parseError && (
        <div className="cmdError" data-testid="command-parse-error" role="alert">
          <span>{parseError}</span>
          <Button
            size="small"
            type="text"
            aria-label="关闭提示"
            icon={<CloseOutlined />}
            onClick={() => setParseError("")}
          />
        </div>
      )}
      {missionDraft && (
        <div
          className="cmdInline cmdMissionInline"
          data-testid="mission-inline-confirm"
          role="region"
          aria-label="就地确认任务"
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              if (!(e.target as Element | null)?.closest(".ant-select")) {
                setMissionDraft(null);
              }
              return;
            }
            if (e.key === "Enter") {
              if (
                e.nativeEvent.isComposing ||
                (e.target as Element | null)?.closest(".ant-select")
              ) {
                return;
              }
              e.preventDefault();
              void confirmMission();
            }
          }}
        >
          <Tag color="geekblue" bordered={false}>
            Mission
          </Tag>
          <Input
            size="small"
            aria-label="任务标题"
            style={{ width: 132 }}
            value={missionDraft.title}
            onChange={(e) =>
              setMissionDraft({ ...missionDraft, title: e.target.value })
            }
          />
          <Select
            mode="multiple"
            size="small"
            aria-label="目标槽位"
            maxTagCount={1}
            style={{ minWidth: 118, maxWidth: 150 }}
            getPopupContainer={() => wrapRef.current ?? document.body}
            value={missionDraft.slots}
            options={state.slots.map((s) => ({
              value: s.slot_id,
              label: s.slot_id,
            }))}
            onChange={(slots) => setMissionDraft({ ...missionDraft, slots })}
          />
          <label className="cmdField">
            <span>分钟</span>
            <InputNumber
              size="small"
              aria-label="时长分钟"
              min={1}
              max={240}
              precision={0}
              value={missionDraft.duration_min}
              onChange={(v) =>
                setMissionDraft({
                  ...missionDraft,
                  duration_min: v ? Number(v) : 30,
                })
              }
            />
          </label>
          <label className="cmdField">
            <span>阈值</span>
            <InputNumber
              size="small"
              aria-label="分值上限"
              min={0}
              max={100}
              placeholder="—"
              value={missionDraft.max_arena_score ?? null}
              onChange={(v) =>
                setMissionDraft({
                  ...missionDraft,
                  max_arena_score: v === null ? null : Number(v),
                })
              }
            />
          </label>
          <span className="grow" />
          <Button
            size="small"
            type="primary"
            icon={<CheckOutlined />}
            loading={submitting}
            data-testid="mission-confirm-btn"
            onClick={() => void confirmMission()}
          >
            启动
          </Button>
          <Button
            size="small"
            type="text"
            aria-label="取消任务草稿"
            icon={<CloseOutlined />}
            onClick={() => setMissionDraft(null)}
          />
        </div>
      )}
      {draft && (
        <div
          className="cmdInline"
          data-testid="command-inline-confirm"
          role="region"
          aria-label="就地确认指令"
          onKeyDown={(e) => {
            if (e.key === "Escape") setDraft(null);
            if (e.key === "Enter") void confirmDraft();
          }}
        >
          <Tag color="blue" bordered={false}>
            {label(draft.slot)}
          </Tag>
          <b>{draft.template.label}</b>
          {Object.entries(draft.template.parameters.properties ?? {}).map(
            ([k, f]) => (
              <label className="cmdField" key={k}>
                <span>{f.title || k}</span>
                {f.type === "integer" || f.type === "number" ? (
                  <InputNumber
                    size="small"
                    aria-label={k}
                    min={f.minimum}
                    max={f.maximum}
                    precision={f.type === "integer" ? 0 : undefined}
                    value={Number(draft.params[k] ?? 1)}
                    onChange={(v) =>
                      setDraft({
                        ...draft,
                        params: { ...draft.params, [k]: v ?? f.minimum ?? 1 },
                      })
                    }
                  />
                ) : f.type === "boolean" ? (
                  <Switch
                    size="small"
                    aria-label={k}
                    checked={Boolean(draft.params[k])}
                    onChange={(v) =>
                      setDraft({
                        ...draft,
                        params: { ...draft.params, [k]: v },
                      })
                    }
                  />
                ) : (
                  <Input
                    size="small"
                    aria-label={k}
                    value={String(draft.params[k] ?? "")}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        params: { ...draft.params, [k]: e.target.value },
                      })
                    }
                  />
                )}
              </label>
            ),
          )}
          <span className="grow" />
          <Button
            size="small"
            type="primary"
            icon={<CheckOutlined />}
            loading={submitting}
            data-testid="command-confirm-btn"
            onClick={() => void confirmDraft()}
          >
            确认
          </Button>
          <Button
            size="small"
            type="text"
            aria-label="取消"
            icon={<CloseOutlined />}
            onClick={() => setDraft(null)}
          />
        </div>
      )}
      {open && !draft && !missionDraft && (
        <div className="cmdMenu" role="listbox" aria-label="快捷命令">
          {query.trim() && (
            <button
              type="button"
              className={"cmdItem" + (preferNaturalLanguage ? " active" : "")}
              data-testid="command-parse-option"
              disabled={parsing}
              onClick={() => void parseNaturalLanguage()}
            >
              <EnterOutlined />
              <b>解析指令：{query.trim()}</b>
              <span className="grow" />
              <small>
                {parsing
                  ? "解析中…"
                  : preferNaturalLanguage
                    ? "Enter · 自然语言"
                    : "自然语言"}
              </small>
            </button>
          )}
          {!selectable.length && !query.trim() && (
            <div className="cmdEmpty">无匹配项</div>
          )}
          {groups.map((g) => {
            const sub = selectable.filter((i) => i.group === g);
            if (!sub.length) return null;
            return (
              <div key={g}>
                <div className="cmdGroup">{g}</div>
                {sub.map((item) => {
                  const idx = selectable.indexOf(item);
                  return (
                    <button
                      type="button"
                      key={item.id}
                      role="option"
                      aria-selected={idx === active}
                      disabled={item.disabled}
                      className={
                        "cmdItem" + (idx === active ? " active" : "")
                      }
                      onMouseEnter={() => setActive(idx)}
                      onClick={item.onSelect}
                    >
                      {item.icon}
                      <b>{item.title}</b>
                      <span className="grow" />
                      <small>{item.hint}</small>
                    </button>
                  );
                })}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
