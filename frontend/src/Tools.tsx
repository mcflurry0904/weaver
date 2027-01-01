import { useEffect, useState } from "react";
import {
  Alert,
  App,
  Button,
  Collapse,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Switch,
  Tag,
} from "antd";
import {
  AimOutlined,
  AppstoreAddOutlined,
  BlockOutlined,
  CheckCircleFilled,
  DownOutlined,
  EditOutlined,
  PlayCircleOutlined,
  RightOutlined,
  SendOutlined,
  SwapOutlined,
  ToolOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  cartridge,
  label,
  modes,
  type Cloth,
  type Goal,
  type Run,
  type Schema,
  type Slot,
  type Template,
} from "./services/types";

type Props = {
  s: Slot;
  path: string;
  disabled: boolean;
  ready: boolean;
  autoCruise: boolean;
  busy: boolean;
  run?: Run;
  cloths: Cloth[];
  failed: boolean;
};

const captions: Record<string, string> = {
  count: "执行次数",
  rounds: "轮数",
  target: "目标",
  text: "内容",
  strokes: "笔画数",
  steps: "探索步数",
  goal: "玩法目标（可选）",
};
function Parameters({
  schema,
  keyPrefix = "",
}: {
  schema: Schema;
  keyPrefix?: string;
}) {
  return (
    <>
      {Object.entries(schema.properties ?? {}).map(([key, field]) => {
        const title = field.title || captions[key] || key;
        const required = schema.required?.includes(key);
        return (
          <Form.Item
            key={`${keyPrefix}:${key}`}
            name={key}
            label={title}
            initialValue={
              field.default ??
              (required && field.type === "boolean" ? false : undefined)
            }
            valuePropName={field.type === "boolean" ? "checked" : "value"}
            rules={[{ required, message: "请填写" + title }]}
          >
            {field.enum ? (
              <Select
                aria-label={key}
                virtual={field.enum.length > 32}
                placeholder={required ? "请选择" : "可选"}
                allowClear={!required}
                options={field.enum.map((v) => ({ value: v, label: v }))}
              />
            ) : field.type === "integer" || field.type === "number" ? (
              <InputNumber
                aria-label={key}
                min={field.minimum}
                max={field.maximum}
                precision={field.type === "integer" ? 0 : undefined}
                style={{ width: "100%" }}
              />
            ) : field.type === "boolean" ? (
              <Switch aria-label={key} />
            ) : (
              <Input aria-label={key} maxLength={field.maxLength} />
            )}
          </Form.Item>
        );
      })}
    </>
  );
}

const clothKey = (c: Cloth) => c.provider_id + "/" + c.cloth_id;
function Mount({
  s,
  cloths,
  path,
  busy,
  disabled,
  failed,
  close,
}: Props & { close: () => void }) {
  const [selected, select] = useState("");
  const [route, pick] = useState("");
  const [posting, pending] = useState(false);
  const [mountError, setMountError] = useState("");
  const [form] = Form.useForm();
  const cloth = selected
    ? cloths.find((c) => clothKey(c) === selected)
    : cloths[0];
  const currentKey = cloth ? clothKey(cloth) : "";
  const unlisted =
    cloth?.slot_bindings.length && !cloth.slot_bindings.includes(s.slot_id);

  useEffect(() => {
    form.resetFields();
    form.setFieldsValue({ seed: 42 });
    setMountError("");
  }, [currentKey, form]);

  const handleConfirm = async () => {
    if (!cloth || posting || disabled) return;
    if (busy) {
      setMountError("当前机位忙碌中，请等待动作结束或先停止巡航");
      return;
    }
    setMountError("");
    let values: { seed: number; [key: string]: unknown };
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const { seed, ...rawParams } = values;
    const required = new Set(cloth.params_schema.required ?? []);
    const params: Record<string, string | number | boolean> = {};
    for (const [k, v] of Object.entries(rawParams)) {
      if (v === undefined || v === null) continue;
      if (typeof v === "string" && v === "" && !required.has(k)) continue;
      params[k] = v as string | number | boolean;
    }
    pending(true);
    try {
      await request<Slot>(
        path + "/mount-cloth",
        {
          provider_id: cloth.provider_id,
          cloth_id: cloth.cloth_id,
          route: route || cloth.default_route,
          seed: seed ?? 42,
          params,
        },
        "POST",
      );
      close();
    } catch (e) {
      setMountError((e as Error).message || "挂载请求失败，请稍后重试");
    } finally {
      pending(false);
    }
  };

  return (
    <Modal
      title={"挂载魔法布　/　" + label(s)}
      open
      centered
      width={732}
      okText="确认挂载"
      cancelText="取消"
      confirmLoading={posting}
      onCancel={close}
      onOk={() => void handleConfirm()}
      okButtonProps={{ disabled: disabled || busy || !cloth }}
      closable={!posting}
      maskClosable={!posting}
      keyboard={!posting}
      cancelButtonProps={{ disabled: posting }}
    >
      {cloths.length ? (
        <div className="mountBody">
          <div className="clothList">
            <strong>可用布匹 · {cloths.length}</strong>
            {cloths.map((c) => (
              <button
                key={clothKey(c)}
                data-testid={"cloth-" + c.cloth_id}
                type="button"
                aria-pressed={c === cloth}
                disabled={posting}
                onClick={() => {
                  select(clothKey(c));
                  pick("");
                }}
              >
                <span className="row">
                  <b>{c.label}</b>
                  <span className="grow" />
                  {c === cloth && <CheckCircleFilled />}
                </span>
                <small>
                  {c.provider_name} · {c.cloth_id}
                </small>
                {c.internal && <small>内部模板</small>}
              </button>
            ))}
          </div>
          {cloth ? (
            <Form
              key={currentKey}
              form={form}
              layout="vertical"
              requiredMark={false}
              preserve={false}
              disabled={posting}
              onFinish={() => void handleConfirm()}
            >
              <strong>{cloth.label}</strong>
              <p className="hint">{cloth.description || cloth.provider_id}</p>
              {mountError && (
                <Alert
                  type="error"
                  showIcon
                  style={{ marginBottom: 8 }}
                  message={mountError}
                />
              )}
              {!!unlisted && (
                <Alert
                  type="warning"
                  message="此服务未列出当前机位，是否可挂载以服务回执为准"
                />
              )}
              <b>入口路由</b>
              <div className="routes">
                {cloth.routes.map((r) => (
                  <button
                    type="button"
                    disabled={posting}
                    key={r}
                    onClick={() => pick(r)}
                    aria-pressed={r === (route || cloth.default_route)}
                    data-testid={"route-" + r}
                  >
                    {r}
                  </button>
                ))}
              </div>
              <div className="mountFields">
                <Form.Item
                  label="种子 seed"
                  name="seed"
                  initialValue={42}
                  rules={[{ required: true, message: "请填写种子" }]}
                >
                  <InputNumber precision={0} style={{ width: "100%" }} />
                </Form.Item>
                <Parameters schema={cloth.params_schema} keyPrefix={currentKey} />
              </div>
              <b>支持的指令</b>
              <div className="skillList">
                {cloth.skills.length ? (
                  cloth.skills.map((t) => <Tag key={t.skill}>{t.label}</Tag>)
                ) : (
                  <small>暂未上报技能</small>
                )}
              </div>
              {busy && (
                <Alert type="warning" message="请等待当前动作与宏结束" />
              )}
            </Form>
          ) : (
            <Empty description="服务已离线，请重新选择" />
          )}
        </div>
      ) : (
        <Empty
          description={
            failed
              ? "服务目录暂不可用，正在重试"
              : "暂无在线布匹，启动 magic-cloth 服务即可接入"
          }
        />
      )}
    </Modal>
  );
}

function Carrier(props: Props) {
  const { s, cloths, path, disabled, busy } = props;
  const [open, toggle] = useState(false);
  const [posting, pending] = useState(false);
  const mounted = s.target_kind === "magic_cloth";
  const current = cloths.find(
    (c) =>
      c.provider_id === s.cloth_provider_id && c.cloth_id === s.cartridge_id,
  );
  const send = useCommand();
  const { message } = App.useApp();
  const unmount = async () => {
    pending(true);
    const result = await send<Slot>(path + "/mount-cloth", {}, "DELETE");
    if (result?.paused)
      message.warning("已恢复默认档案，机位已暂停，请核对设备画面再恢复");
    pending(false);
  };
  return (
    <section className="carrier">
      <div className="row sectionTitle">
        <BlockOutlined />
        <strong>载体</strong>
        <span className="grow" />
        <small>{s.cartridge_id}</small>
      </div>
      <div className="carrierRow row">
        <i className={"dot " + (mounted && !current ? "neutral" : "ok")} />
        <b className="ellipsis">{current?.label || cartridge(s)}</b>
        {mounted && (
          <small className="ellipsis">
            {s.cloth_route} · seed {s.cloth_seed}
          </small>
        )}
      </div>
      <div className="row">
        <Button
          block
          size="small"
          icon={mounted ? <SwapOutlined /> : <AppstoreAddOutlined />}
          data-testid="mount-cloth"
          disabled={disabled || posting}
          onClick={() => toggle(true)}
        >
          {mounted ? "切换魔法布" : "挂载魔法布"}
        </Button>
        {mounted && (
          <Button
            size="small"
            data-testid="unmount-cloth"
            type="text"
            disabled={disabled || busy}
            loading={posting}
            onClick={unmount}
          >
            卸载
          </Button>
        )}
      </div>
      {open && <Mount {...props} close={() => toggle(false)} />}
    </section>
  );
}

function Launch({ s, path, disabled, ready, run, cloths }: Props) {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [skill, select] = useState("");
  const [posting, pending] = useState(false);
  const [saving, setSaving] = useState(false);
  const send = useCommand();
  const { message } = App.useApp();
  const profile = {
    target_kind: s.target_kind,
    cartridge_id: s.cartridge_id,
    ...(s.cloth_provider_id ? { provider_id: s.cloth_provider_id } : {}),
  };
  const query = new URLSearchParams(profile).toString();
  useEffect(() => {
    let active = true;
    request<Template[]>("/macros/catalog?" + query)
      .then((list) => {
        if (!active) return;
        if (
          s.target_kind === "magic_cloth" &&
          !list.some((item) => item.skill === "cloth_explore")
        ) {
          setTemplates([
            ...list,
            {
              skill: "cloth_explore",
              label: "自由探索互动",
              parameters: {
                properties: {
                  steps: {
                    type: "integer",
                    minimum: 1,
                    maximum: 20,
                    default: 3,
                    title: "探索步数",
                  },
                  goal: {
                    type: "string",
                    maxLength: 120,
                    title: "玩法目标（可选）",
                  },
                },
                required: ["steps"],
              },
            },
          ]);
        } else {
          setTemplates(list);
        }
      })
      .catch(() => {
        if (active) {
          setTemplates([]);
          message.error("技能加载失败");
        }
      });
    return () => {
      active = false;
    };
  }, [query, cloths, message]);
  const blocked = disabled || !ready || s.hot || s.paused || saving;
  const change = async (fields: Partial<Slot>) => {
    setSaving(true);
    await send(path + "/profile", fields, "PATCH");
    setSaving(false);
  };
  const issue = async (g: Goal) => {
    if (posting || blocked) return;
    pending(true);
    await send(path + "/macros", g, "POST");
    pending(false);
  };
  return (
    <section>
      <div className="row sectionTitle">
        <strong>机位指令</strong>
        <span className="grow" />
        {s.target_kind === "web_mock" ? (
          <Segmented<Slot["control_mode"]>
            size="small"
            disabled={disabled || saving}
            value={s.control_mode}
            onChange={(control_mode) => change({ control_mode })}
            options={[
              { value: "patrol", label: "参与自动" },
              { value: "macro", label: "仅人工" },
            ]}
          />
        ) : (
          <Tag bordered={false}>仅人工</Tag>
        )}
      </div>
      <Segmented
        block
        size="small"
        value={run?.execution_mode || s.default_execution_mode}
        disabled={disabled || saving}
        options={modes}
        onChange={(default_execution_mode) =>
          change({ default_execution_mode })
        }
      />
      {run?.status === "AWAITING_APPROVAL" && (
        <small className="strategyNote">策略变更对后续步骤生效</small>
      )}
      <div className="commands">
        {templates.map((t) => (
          <div
            className={"command" + (t.skill === skill ? " expanded" : "")}
            key={t.skill}
          >
            <button
              type="button"
              data-testid={"skill-" + t.skill}
              aria-expanded={skill === t.skill}
              onClick={() => select(t.skill === skill ? "" : t.skill)}
            >
              {t.skill === "recalibrate_slot" ? (
                <AimOutlined />
              ) : (
                <PlayCircleOutlined />
              )}
              <b>{t.label}</b>
              <span className="grow" />
              {t.unavailable_reason && <small>未装配</small>}
              {skill === t.skill ? <DownOutlined /> : <RightOutlined />}
            </button>
            {skill === t.skill &&
              (t.unavailable_reason ? (
                <p className="hint">{t.unavailable_reason}</p>
              ) : (
                <Form
                  key={t.skill}
                  layout="vertical"
                  requiredMark={false}
                  className="params"
                  onFinish={(params) => issue({ skill: t.skill, params })}
                >
                  <Parameters schema={t.parameters} keyPrefix={t.skill} />
                  <Button
                    type="primary"
                    size="small"
                    loading={posting}
                    htmlType="submit"
                    block
                    disabled={blocked}
                    icon={<SendOutlined />}
                  >
                    加入队列
                  </Button>
                </Form>
              ))}
          </div>
        ))}
        {!templates.length && <small>当前载体暂无可用指令</small>}
      </div>
    </section>
  );
}

function Manual({ s, path, disabled, ready, busy }: Props) {
  const send = useCommand();
  const [name, write] = useState(s.display_label);
  const blocked = disabled || !ready || busy || s.paused || s.hot;
  return (
    <Collapse
      size="small"
      ghost
      items={[
        {
          key: "tools",
          label: (
            <span>
              <ToolOutlined /> 底层手控与机位设置
            </span>
          ),
          children: (
            <>
              <div className="debug">
                {["target_grid", "feed_scroll", "recalibrate"].map((p, i) => (
                  <Button
                    key={p}
                    size="small"
                    disabled={blocked || (i !== 2 && (s.faulted || s.drift))}
                    onClick={() =>
                      send(
                        path + "/tasks",
                        i === 2 ? { kind: p } : { policy: p },
                        "POST",
                      )
                    }
                  >
                    {["单点", "上滑", "视觉重标定"][i]}
                  </Button>
                ))}
              </div>
              <div className="row rename">
                <Input
                  size="small"
                  aria-label="机位名称"
                  value={name}
                  onChange={(e) => write(e.target.value)}
                  maxLength={48}
                  placeholder={s.slot_id}
                />
                <Button
                  size="small"
                  icon={<EditOutlined />}
                  disabled={disabled || name === s.display_label}
                  onClick={() =>
                    send(
                      path + "/profile",
                      { display_label: name.trim() },
                      "PATCH",
                    )
                  }
                >
                  改名
                </Button>
              </div>
            </>
          ),
        },
      ]}
    />
  );
}

export function Tools(props: Props) {
  return (
    <aside className="tools">
      <Carrier {...props} />
      <div className="sectionRule" />
      <Launch {...props} />
      <div className="sectionRule" />
      <Manual {...props} />
    </aside>
  );
}
