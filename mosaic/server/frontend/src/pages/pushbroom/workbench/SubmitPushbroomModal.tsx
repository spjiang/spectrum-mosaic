import { useEffect, useState } from "react";
import { Flex, Input, InputNumber, Modal, Radio, Select, Typography, message } from "antd";
import FieldHelp from "../../../components/FieldHelp";
import { ApiError, api, type PushbroomFlightItem, type PushbroomJob, type PushbroomScheme } from "../../../api";
import { parseBandList } from "../labels";

/** 提交推扫拼图：从架次操作菜单打开 */
export default function SubmitPushbroomModal({
  flight,
  open,
  onClose,
  onSubmitted,
}: {
  flight: PushbroomFlightItem;
  open: boolean;
  onClose: () => void;
  onSubmitted: (job: PushbroomJob) => void;
}) {
  const [title, setTitle] = useState("");
  const [gsdMode, setGsdMode] = useState<"auto" | "manual">("auto");
  const [gsdCm, setGsdCm] = useState<number | null>(null);
  const [bandMode, setBandMode] = useState<"all" | "pick">("all");
  const [bandsText, setBandsText] = useState("");
  const [optionError, setOptionError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [schemes, setSchemes] = useState<PushbroomScheme[]>([]);
  const [schemeId, setSchemeId] = useState<string | undefined>(undefined);
  const f = flight.flight;

  useEffect(() => {
    if (!open) return;
    setSchemeId(undefined);
    api
      .pushbroomSchemes()
      .then(setSchemes)
      .catch(() => setSchemes([]));
  }, [open]);

  async function submit() {
    setOptionError("");
    let bands: number[] | undefined;
    if (bandMode === "pick") {
      try {
        bands = parseBandList(bandsText, f.bands);
      } catch (err) {
        setOptionError((err as Error).message);
        return;
      }
    }
    if (gsdMode === "manual" && !gsdCm) {
      setOptionError("请填写分辨率");
      return;
    }
    setSubmitting(true);
    try {
      const job = await api.pushbroomCreate({
        input_dir: flight.input_dir,
        title: title.trim() || undefined,
        ...(schemeId ? { scheme_id: schemeId } : {}),
        params: {
          ...(gsdMode === "manual" && gsdCm ? { gsd_m: gsdCm / 100 } : {}),
          ...(bands ? { bands } : {}),
        },
      });
      message.success(`推扫任务 #${job.seq} 已提交`);
      onClose();
      onSubmitted(job);
    } catch (err) {
      const detail = err instanceof ApiError ? (err.detail as { check?: { errors?: string[] } } | undefined) : undefined;
      message.error(detail?.check?.errors?.[0] || (err as Error).message || String(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Modal
      title={`提交拼图 · ${flight.name}`}
      open={open}
      onCancel={onClose}
      okText="提交"
      confirmLoading={submitting}
      onOk={submit}
      destroyOnClose
      width={480}
    >
      <Flex vertical gap={16}>
        <div>
          <FieldHelp
            label="任务名称"
            help="显示在推扫任务列表里的名称，便于区分同一架次的多次提交。留空则默认使用架次目录名（如当前架次名）。"
          />
          <Input
            maxLength={120}
            placeholder={`不填用 ${flight.name}`}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            style={{ marginTop: 6 }}
          />
        </div>
        <div>
          <FieldHelp
            label="任务方案"
            help="选用一套推扫任务方案。不选则使用全局参数。这里的方案和框幅拼图的参数方案无关。"
          />
          <Select
            allowClear
            placeholder="不选，使用全局参数"
            value={schemeId}
            onChange={(value) => setSchemeId(value)}
            options={schemes.map((item) => ({ value: item.id, label: `#${item.seq} ${item.name}` }))}
            style={{ width: "100%", marginTop: 6 }}
          />
        </div>
        <div>
          <FieldHelp
            label="成果分辨率"
            help="地面采样间隔（GSD），即成果影像上每个像元对应的实地边长。自动模式根据航高与相机参数估算；指定时可手动填写厘米值。数值越小影像越细腻，但计算更慢、成果文件更大。"
          />
          <Radio.Group value={gsdMode} onChange={(e) => setGsdMode(e.target.value)} style={{ display: "block", marginTop: 6 }}>
            <Radio value="auto">自动（按航高和相机估算）</Radio>
            <Radio value="manual">指定</Radio>
          </Radio.Group>
          {gsdMode === "manual" && (
            <Flex align="center" gap={8} style={{ marginTop: 8 }} wrap>
              <FieldHelp label="指定值" help="单位厘米（cm）。常见范围约 1～50 cm，需与飞行高度和期望的成品精度匹配；超出范围可能被后端拒绝。" />
              <InputNumber min={1} max={200} step={0.5} suffix="cm" value={gsdCm} onChange={setGsdCm} style={{ width: 160 }} />
            </Flex>
          )}
        </div>
        <div>
          <FieldHelp
            label="输出波段"
            help="决定本次任务「架次名_mosaic.spe」里写几条光谱（成果路径在任务详情 → 成果文件，或打包下载）。全部波段：spe 波段数与架次头文件相同，是完整拼图立方体。指定波段：只写入下面填的序号，体积更小、更快。页面「结果预览」仅是 RGB 快视图，完整高光谱在 spe/hdr 中，与此处选项一致。"
          />
          <Radio.Group value={bandMode} onChange={(e) => setBandMode(e.target.value)} style={{ display: "block", marginTop: 6 }}>
            <Radio value="all">全部波段</Radio>
            <Radio value="pick">指定波段</Radio>
          </Radio.Group>
          {bandMode === "pick" && (
            <div style={{ marginTop: 8 }}>
              <FieldHelp
                label="波段序号"
                help="仅「指定波段」时填写：写入 mosaic.spe 的波段序号（从 1 起，与 ENVI 一致）。例：48, 150, 208 或 1-10,50；不是波长 nm。RGB 快视图仍由头文件 default bands 生成，与这里选的输出波段可以不同。"
              />
              <Input
                style={{ marginTop: 6 }}
                placeholder={`例如 48, 150, 208${f.bands ? `（共 ${f.bands} 个）` : ""}`}
                value={bandsText}
                onChange={(e) => setBandsText(e.target.value)}
              />
            </div>
          )}
        </div>
        {optionError && <Typography.Text type="danger">{optionError}</Typography.Text>}
      </Flex>
    </Modal>
  );
}