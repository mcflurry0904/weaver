import { useEffect, useMemo, useRef, useState } from "react";
import { Button, Input, InputNumber, Switch, Tag } from "antd";
import type { InputRef } from "antd";
import {
  AimOutlined,
  CheckOutlined,
  CloseOutlined,
  MobileOutlined,
  PauseCircleOutlined,
  PartitionOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  ScanOutlined,
  SearchOutlined,
  SwapOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  cartridge,
  label,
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
};

export function CommandBar({
  state,
  root,
  selected,
  disabled,
  focus,
  openQueue,
  openSwimlane,
}: {
  state: Snapshot;
  root: string;
  selected?: Slot;
  disabled: boolean;
  focus: (id: string) => void;
  openQueue: () => void;
  openSwimlane: () => void;
}) {
  const inputRef = useRef<InputRef>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [draft, setDraft] = useState<Draft | null>(null);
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
    if (!open && !draft) return;
    const onDown = (e: PointerEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) {
        setOpen(false);
        setDraft(null);
      }
    };
    document.addEventListener("pointerdown", onDown);
    return () => document.removeEventListener("pointerdown", onDown);
  }, [open, draft]);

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

  const confirmDraft = async () => {
    if (!draft || submitting) return;
    setSubmitting(true);
    const res = await send(
      `${root}/slots/${draft.slot.slot_id}/macros`,
      { skill: draft.template.skill, params: draft.params },
      "POST",
    );
    setSubmitting(false);
    if (res) {
      setDraft(null);
      setQuery("");
    }
  };

  const groups: CommandItem["group"][] = ["指令模板", "动作", "机位"];
  const selectable = items;

  return (
    <div className="cmdWrap" ref={wrapRef}>
      <Input
        ref={inputRef}
        data-testid="command-input"
        aria-label="命令与跳转"
        prefix={<SearchOutlined className="cmdIcon" />}
        suffix={<kbd className="cmdKey">Ctrl K</kbd>}
        placeholder="输入机位、指令或操作…"
        value={query}
        allowClear
        onFocus={() => {
          setOpen(true);
        }}
        onChange={(e) => {
          setQuery(e.target.value);
          setOpen(true);
          setDraft(null);
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            setOpen(false);
            setDraft(null);
            inputRef.current?.blur();
            return;
          }
          if (draft && e.key === "Enter") {
            e.preventDefault();
            void confirmDraft();
            return;
          }
          if (!open || !selectable.length) return;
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
      {open && !draft && (
        <div className="cmdMenu" role="listbox" aria-label="快捷命令">
          {!selectable.length && <div className="cmdEmpty">无匹配项</div>}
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
