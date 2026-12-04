import { useCallback, useEffect, useMemo, useState } from "react";
import { Button, Flex, Typography, message } from "antd";
import { api, type PushbroomProcessCatalog } from "../../api";
import { sameProcessValues } from "./ProcessFields";
import ProcessWorkflow from "./ProcessWorkflow";

/** 推扫全局处理参数。没选处理方案的拼图，以及标定，用这一组。 */
export default function PushbroomParamsPage() {
  const [catalog, setCatalog] = useState<PushbroomProcessCatalog | null>(null);
  const [values, setValues] = useState<Record<string, number>>({});
  const [saved, setSaved] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const apply = useCallback((data: PushbroomProcessCatalog) => {
    setCatalog(data);
    setValues(data.values);
    setSaved(data.values);
  }, []);

  useEffect(() => {
    api
      .pushbroomProcess()
      .then(apply)
      .catch((err: Error) => message.error(err.message || "读取参数失败"))
      .finally(() => setLoading(false));
  }, [apply]);

  const dirty = useMemo(() => !sameProcessValues(values, saved), [values, saved]);

  function change(key: string, value: number) {
    setValues((prev) => ({ ...prev, [key]: value }));
  }

  async function save(next: Record<string, number>) {
    setSaving(true);
    try {
      apply(await api.pushbroomSaveProcess(next));
      message.success("已保存。没选任务方案的拼图，以及标定，使用这组参数");
    } catch (err) {
      message.error((err as Error).message || "保存失败");
    } finally {
      setSaving(false);
    }
  }

  function restoreDefaults() {
    if (!catalog) return;
    const next: Record<string, number> = {};
    for (const group of catalog.groups) {
      for (const field of group.fields) next[field.key] = field.default;
    }
    void save(next);
  }

  return (
    <Flex vertical gap={16}>
      <Flex justify="space-between" align="flex-start" gap={16} wrap>
        <div>
          <Typography.Title level={4} style={{ marginTop: 0 }}>
            全局参数
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
            这是推扫的全局参数，和框幅的参数方案无关。提交拼图时如果没有选择任务方案，就用这里的值。标定也用这里的值。正在跑的任务仍用它提交时的值。
          </Typography.Paragraph>
        </div>
        <Flex gap={8}>
          <Button onClick={restoreDefaults} disabled={loading || saving}>
            全部恢复缺省
          </Button>
          <Button type="primary" disabled={!dirty || loading} loading={saving} onClick={() => void save(values)}>
            保存
          </Button>
        </Flex>
      </Flex>
      <ProcessWorkflow groups={catalog?.groups ?? []} values={values} loading={loading} onChange={change} />
    </Flex>
  );
}
