import { useEffect, useState } from "react";
import {
  App,
  Button,
  Collapse,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Switch,
  Tabs,
  Tag,
  Alert,
} from "antd";
import {
  SendOutlined,
  CodeOutlined,
  ArrowRightOutlined,
  ToolOutlined,
  ReadOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
} from "@ant-design/icons";
import { request, useCommand } from "./services/sse";
import {
  cartridge,
  kind,
  modes,
  type Mode,
  type Frame,
  type Slot,
  type Goal,
  type Template,
} from "./services/types";

type Props = {
  s: Slot;
  mode: Mode;
  path: string;
  disabled: boolean;
  ready: boolean;
  frames: Frame[];
  busy: boolean;
  owner?: string;
};
function Launch({ s, path, disabled, ready, mode, busy }: Props) {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [skill, select] = useState("");
  const [text, write] = useState("");
  const [goal, preview] = useState<Goal>();
  const [posting, pending] = useState(false);
  const send = useCommand();
  const { message } = App.useApp();
  const profile = { target_kind: s.target_kind, cartridge_id: s.cartridge_id };
  useEffect(() => {
    let active = true;
    request<Template[]>("/macros/catalog?" + new URLSearchParams(profile))
      .then((list) => {
        if (active) {
          setTemplates(list);
          select(list[0]?.skill || "");
        }
      })
      .catch(() => message.error("模板加载失败"));
    return () => {
      active = false;
    };
  }, [s.target_kind, s.cartridge_id]);
  const template = templates.find((t) => t.skill === skill);
  const blocked = disabled || !ready || s.hot || s.paused;
  const issue = async (g: Goal) => {
    pending(true);
    const response = await send(
      path + "/macros",
      { ...g, execution_mode: mode },
      "POST",
      "宏已加入队列",
    );
    pending(false);
    if (response) preview(undefined);
  };
  const parse = async () =>
    preview(await send<Goal>("/macros/parse", { ...profile, text }));
  return (
    <>
      <div className="row">
        <strong>宏模板</strong>
        <span className="grow" />
        <Tag color="blue" bordered={false}>
          {kind(s)}
        </Tag>
      </div>
      <p className="hint">
        适配 {cartridge(s)} · {s.cartridge_id}
      </p>
      {s.target_kind === "magic_cloth" && (
        <Alert type="info" message="模拟验收，不会实际发消息或点赞" />
      )}
      <Select
        aria-label="宏模板"
        value={skill || undefined}
        placeholder="当前卡带暂无模板"
        style={{ width: "100%" }}
        options={templates.map((t) => ({ label: t.label, value: t.skill }))}
        onChange={select}
      />
      {template && (
        <Form
          key={skill}
          layout="vertical"
          className="params"
          onFinish={(params) => issue({ skill, params })}
          requiredMark={false}
        >
          {Object.entries(template.parameters.properties).map(
            ([name, schema]) => (
              <Form.Item
                key={name}
                label={schema.title}
                name={name}
                initialValue={schema.default}
                valuePropName={schema.type === "boolean" ? "checked" : "value"}
                rules={[
                  {
                    required:
                      template.parameters.required?.includes(name) ||
                      schema.type === "integer",
                    message: "请填写" + schema.title,
                  },
                ]}
              >
                {schema.type === "integer" ? (
                  <InputNumber
                    min={schema.minimum}
                    max={schema.maximum}
                    precision={0}
                    style={{ width: "100%" }}
                  />
                ) : schema.type === "boolean" ? (
                  <Switch />
                ) : (
                  <Input maxLength={schema.maxLength} />
                )}
              </Form.Item>
            ),
          )}
          <div className="row helper">
            下发模式 <span className="grow" />
            <b>{modes.find((m) => m.value === mode)?.label}</b>
          </div>
          <Button
            size="large"
            loading={posting}
            htmlType="submit"
            block
            type="primary"
            disabled={blocked}
            icon={<SendOutlined />}
          >
            加入队列
          </Button>
        </Form>
      )}
      <div className="sectionRule" />
      <div className="row">
        <CodeOutlined className="blue" />
        <strong>自然语言指令</strong>
      </div>
      <p className="hint">先预览目标与参数，确认后下发</p>
      <Input.TextArea
        value={text}
        onChange={(e) => write(e.target.value)}
        rows={3}
        maxLength={640}
        placeholder={
          "例如，" +
          (s.target_kind === "magic_cloth"
            ? "对A打字发送-你好呀"
            : s.cartridge_id === "target_grid"
              ? "连击 3 次靶心"
              : "浏览 3 屏并互动")
        }
      />
      <Button
        className="parse"
        block
        icon={<ArrowRightOutlined />}
        iconPosition="end"
        disabled={!text.trim()}
        onClick={parse}
      >
        解析预览
      </Button>
      <Modal
        title="确认宏目标"
        open={!!goal}
        onCancel={() => preview(undefined)}
        okText="确认加入队列"
        okButtonProps={{ disabled: blocked }}
        confirmLoading={posting}
        onOk={() => goal && issue(goal)}
      >
        {s.slot_id} / {templates.find((t) => t.skill === goal?.skill)?.label}
        <pre>{JSON.stringify(goal, null, 2)}</pre>
      </Modal>
      <div className="sectionRule" />
      <Collapse
        size="small"
        ghost
        items={[
          {
            key: "debug",
            label: (
              <span>
                <ToolOutlined /> 底层手控调试
              </span>
            ),
            children: (
              <>
                <p className="hint">手控直接执行，请先核对机位与画面。</p>
                <div className="debug">
                  {["target_grid", "feed_scroll", "recalibrate"].map((p, i) => (
                    <Button
                      key={p}
                      size="small"
                      disabled={blocked || busy}
                      onClick={() =>
                        send(
                          path + "/tasks",
                          i === 2 ? { kind: p } : { policy: p },
                          "POST",
                          "已注入任务",
                        )
                      }
                    >
                      {["单点", "上滑", "纠偏"][i]}
                    </Button>
                  ))}
                </div>
              </>
            ),
          },
        ]}
      />
    </>
  );
}
function Profile({ s, path, disabled, busy }: Props) {
  const send = useCommand();
  const [form] = Form.useForm();
  const value = Form.useWatch("target_kind", form) || s.target_kind;
  const cartridges: Record<string, string[]> = {
    web_mock: ["target_grid", "feed_scroll"],
    magic_cloth: ["qq", "keyboard_dojo"],
    real_app: ["custom"],
  };
  return (
    <Form
      form={form}
      layout="vertical"
      initialValues={s}
      onFinish={(fields) =>
        send(path + "/profile", fields, "PATCH", "机位档案已保存")
      }
    >
      <Form.Item name="display_label" label="显示名称">
        <Input maxLength={48} placeholder={s.slot_id} />
      </Form.Item>
      <Form.Item name="target_kind" label="业务档案">
        <Select
          disabled={busy}
          options={Object.keys(cartridges).map((k) => ({
            value: k,
            label: k.replace("_cloth", "-cloth"),
          }))}
          onChange={(k) => form.setFieldValue("cartridge_id", cartridges[k][0])}
        />
      </Form.Item>
      <Form.Item name="cartridge_id" label="卡带">
        <Select
          disabled={busy}
          options={cartridges[value].map((k) => ({ value: k, label: k }))}
        />
      </Form.Item>
      <Form.Item name="default_execution_mode" label="默认执行模式">
        <Select options={modes} />
      </Form.Item>
      <Button
        block
        type="primary"
        htmlType="submit"
        disabled={disabled || busy}
      >
        保存档案
      </Button>
      <p className="hint">
        {busy
          ? "请等待当前动作及宏结束再更换档案。"
          : "档案仅标记当前业务。切换前请核对实际页面。"}
      </p>
    </Form>
  );
}
function Quality({ s, frames, owner, path, ready, disabled, busy }: Props) {
  const check = frames.find((f) => f.verification);
  const survey = frames.find((f) => f.survey)?.survey;
  const send = useCommand();
  return (
    <div className="quality">
      <strong>Eval 与标定</strong>
      <p>{owner ? "让路中 · " + owner : "Weaver 管理机位"}</p>
      <dl>
        <dt>最近视觉验收</dt>
        <dd>{check?.verification?.signal || "暂无"}</dd>
        <dt>中心偏移</dt>
        <dd>{survey?.delta_mm?.toFixed(2) ?? "—"} mm</dd>
        <dt>角度偏差</dt>
        <dd>{survey?.yaw_deg?.toFixed(2) ?? "—"}°</dd>
        <dt>纠偏失败</dt>
        <dd>{s.calibration_failures}</dd>
        <dt>当前漂移</dt>
        <dd>{s.drift ? "是" : "否"}</dd>
      </dl>
      <Button
        block
        disabled={!ready || disabled || busy || s.target_kind !== "web_mock"}
        onClick={() =>
          send(
            path + "/macros",
            { skill: "recalibrate_slot", execution_mode: "step_by_step" },
            "POST",
            "已申请标定",
          )
        }
      >
        发起视觉重标定
      </Button>
    </div>
  );
}
export function Tools(props: Props) {
  const [fold, collapse] = useState(false);
  return (
    <aside className={"tools " + (fold ? "fold" : "")}>
      <Button
        aria-label={fold ? "展开工具栏" : "折叠工具栏"}
        type="text"
        className="toggle"
        icon={fold ? <MenuFoldOutlined /> : <MenuUnfoldOutlined />}
        onClick={() => collapse(!fold)}
      />
      {fold ? (
        <ReadOutlined />
      ) : (
        <Tabs
          tabBarGutter={22}
          items={[
            {
              key: "launch",
              label: "宏指令",
              children: <Launch key={props.s.cartridge_id} {...props} />,
            },
            {
              key: "profile",
              label: "机位档案",
              children: <Profile {...props} />,
            },
            { key: "eval", label: "质检", children: <Quality {...props} /> },
          ]}
        />
      )}
    </aside>
  );
}
