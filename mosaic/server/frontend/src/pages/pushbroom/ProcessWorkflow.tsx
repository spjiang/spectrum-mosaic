import { useMemo, useState } from "react";
import { Card, Modal, Spin, Tag, Typography } from "antd";
import { SettingOutlined } from "@ant-design/icons";
import type { PushbroomProcessField } from "../../api";
import { PB_STAGES } from "./labels";
import ProcessFieldGrid from "./ProcessFields";

type Group = { id: string; title: string; fields: PushbroomProcessField[] };

/** 镶嵌这一步用的项。其余预览项归到写成果。漏掉的新字段也归到写成果，避免从页面消失。 */
const MOSAIC_KEYS = new Set(["newton_iterations", "outline_step", "feather_m"]);

const NODE_HINT: Record<string, string> = {
  P0_check: "核对影像、定位和相机头文件是否齐全。",
  P1_trajectory: "把定位时间和影像行号对齐，并平滑航向。",
  P2_strips: "从航迹切出稳定直线段，丢掉转弯、悬停和过短的段。",
  P3_align: "先找整条平移，再逐块精配准，最后沿航向弯曲。安装自检也在这一步给出。",
  P4_mosaic: "把各航带重采样到同一地面网格，并在接缝处做显示过渡。",
  P5_products: "写出预览图，并设置亮度和颜色。立方体本身不在这里改。",
  P6_report: "汇总覆盖和配准情况，写出报告。",
};

/** 参数分组挂到真正会跑的步骤上。和任务进度里的 P0–P6 是同一步。 */
const NODE_GROUPS: Record<string, string[]> = {
  P1_trajectory: ["clock"],
  P2_strips: ["strips"],
  P3_align: ["align", "refine", "tie", "cal"],
};

function groupsFor(stageId: string, groups: Group[]): Group[] {
  if (stageId === "P4_mosaic" || stageId === "P5_products") {
    const view = groups.find((group) => group.id === "view");
    if (!view) return [];
    const fields =
      stageId === "P4_mosaic"
        ? view.fields.filter((field) => MOSAIC_KEYS.has(field.key))
        : view.fields.filter((field) => !MOSAIC_KEYS.has(field.key));
    if (!fields.length) return [];
    return [{ id: stageId, title: stageId === "P4_mosaic" ? "镶嵌" : "预览", fields }];
  }
  const ids = NODE_GROUPS[stageId] ?? [];
  return groups.filter((group) => ids.includes(group.id));
}

function changedCount(groups: Group[], values: Record<string, number>): number {
  let count = 0;
  for (const group of groups) {
    for (const field of group.fields) {
      if (Number(values[field.key] ?? field.value) !== field.default) count += 1;
    }
  }
  return count;
}

/** 按推扫实际运行步骤排参数。点节点只改这一步。 */
export default function ProcessWorkflow({
  groups,
  values,
  loading,
  disabled,
  onChange,
}: {
  groups: Group[];
  values: Record<string, number>;
  loading?: boolean;
  disabled?: boolean;
  onChange: (key: string, value: number) => void;
}) {
  const [active, setActive] = useState<string | null>(null);
  const byStage = useMemo(() => {
    const map: Record<string, Group[]> = {};
    for (const stage of PB_STAGES) map[stage.id] = groupsFor(stage.id, groups);
    return map;
  }, [groups]);
  const activeGroups = active ? byStage[active] ?? [] : [];
  const activeMeta = PB_STAGES.find((stage) => stage.id === active);

  return (
    <>
      <Card
        className="mosaic-panel"
        title="推扫执行节点"
        extra={<Typography.Text type="secondary">顺序和任务进度相同。点节点改这一步的参数</Typography.Text>}
      >
        {loading ? (
          <div style={{ padding: 48, textAlign: "center" }}>
            <Spin />
          </div>
        ) : (
        <div className="workflow-rail">
          {PB_STAGES.map((stage, idx) => {
            const nodeGroups = byStage[stage.id] ?? [];
            const total = nodeGroups.reduce((sum, group) => sum + group.fields.length, 0);
            const changed = changedCount(nodeGroups, values);
            return (
              <div key={stage.id} className="workflow-item">
                {idx > 0 && <div className="workflow-arrow" aria-hidden />}
                <button
                  type="button"
                  className={`workflow-node${active === stage.id ? " is-active" : ""}`}
                  onClick={() => setActive(stage.id)}
                >
                  <div className="workflow-node-index">{idx}</div>
                  <div className="workflow-node-body">
                    <div className="workflow-node-title">{stage.label}</div>
                    <div className="workflow-node-code">{stage.id}</div>
                    <div className="workflow-node-hint">{NODE_HINT[stage.id]}</div>
                    <div className="workflow-node-meta">
                      {total === 0 ? (
                        <Tag style={{ margin: 0 }}>自动</Tag>
                      ) : changed > 0 ? (
                        <Tag color="blue" style={{ margin: 0 }}>
                          已改 {changed}
                        </Tag>
                      ) : (
                        <Tag style={{ margin: 0 }}>{total} 项</Tag>
                      )}
                      <SettingOutlined style={{ color: "var(--mosaic-primary)" }} />
                    </div>
                  </div>
                </button>
              </div>
            );
          })}
        </div>
        )}
      </Card>
      <Modal
        title={activeMeta ? `${activeMeta.label}（${activeMeta.id}）` : "节点参数"}
        open={!!active}
        onCancel={() => setActive(null)}
        onOk={() => setActive(null)}
        okText={activeGroups.length ? "完成" : "知道了"}
        cancelText="关闭"
        cancelButtonProps={activeGroups.length ? undefined : { style: { display: "none" } }}
        width={960}
        styles={{ body: { maxHeight: "70vh", overflowY: "auto", paddingTop: 8 } }}
        destroyOnHidden
      >
        <Typography.Paragraph type="secondary" style={{ marginBottom: 16 }}>
          {active ? NODE_HINT[active] : ""}
          {activeGroups.length ? " 问号里是每一项的说明和允许范围。" : " 这一步按数据自动完成，没有可调参数。"}
        </Typography.Paragraph>
        {activeGroups.length > 0 && (
          <ProcessFieldGrid groups={activeGroups} values={values} loading={loading} disabled={disabled} onChange={onChange} />
        )}
      </Modal>
    </>
  );
}
