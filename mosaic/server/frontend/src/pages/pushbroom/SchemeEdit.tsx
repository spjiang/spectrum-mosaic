import { useEffect, useMemo, useState } from "react";
import { Button, Card, Flex, Input, Typography, message } from "antd";
import { ArrowLeftOutlined } from "@ant-design/icons";
import { useNavigate, useParams } from "react-router-dom";
import { api, type PushbroomProcessCatalog } from "../../api";
import { useAuth } from "../../auth";
import { canConfigure } from "../../roles";
import { sameProcessValues } from "./ProcessFields";
import ProcessWorkflow from "./ProcessWorkflow";

/** 新建或编辑一套推扫处理方案。初始值来自当前全局参数，保存后与全局分开。 */
export default function SchemeEditPage() {
  const { id } = useParams();
  const creating = !id;
  const nav = useNavigate();
  const { roles } = useAuth();
  const allowEdit = canConfigure(roles);
  const [catalog, setCatalog] = useState<PushbroomProcessCatalog | null>(null);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [values, setValues] = useState<Record<string, number>>({});
  const [saved, setSaved] = useState<Record<string, number>>({});
  const [savedName, setSavedName] = useState("");
  const [savedDescription, setSavedDescription] = useState("");
  const [seq, setSeq] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    Promise.all([api.pushbroomProcess(), creating ? Promise.resolve(null) : api.pushbroomScheme(id)])
      .then(([fields, scheme]) => {
        if (cancelled) return;
        setCatalog(fields);
        const next = scheme ? scheme.values : fields.values;
        setValues(next);
        setSaved(next);
        setName(scheme?.name ?? "");
        setSavedName(scheme?.name ?? "");
        setDescription(scheme?.description ?? "");
        setSavedDescription(scheme?.description ?? "");
        setSeq(scheme?.seq ?? null);
      })
      .catch((err: Error) => {
        if (!cancelled) message.error(err.message || "读取任务方案失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [creating, id]);

  const dirty = useMemo(
    () => name.trim() !== savedName || description.trim() !== savedDescription || !sameProcessValues(values, saved),
    [name, savedName, description, savedDescription, values, saved],
  );

  function change(key: string, value: number) {
    setValues((prev) => ({ ...prev, [key]: value }));
  }

  function restoreDefaults() {
    if (!catalog) return;
    const next: Record<string, number> = {};
    for (const group of catalog.groups) {
      for (const field of group.fields) next[field.key] = field.default;
    }
    setValues(next);
  }

  async function save() {
    const cleaned = name.trim();
    if (!cleaned) {
      message.error("请填写方案名称");
      return;
    }
    setSaving(true);
    try {
      const body = { name: cleaned, description: description.trim(), values };
      const savedRow = creating ? await api.pushbroomCreateScheme(body) : await api.pushbroomSaveScheme(id, body);
      message.success(creating ? "已新建任务方案" : "已保存任务方案");
      if (creating) {
        nav(`/pushbroom/schemes/${savedRow.id}`, { replace: true });
        return;
      }
      setSaved(savedRow.values);
      setValues(savedRow.values);
      setName(savedRow.name);
      setSavedName(savedRow.name);
      setDescription(savedRow.description);
      setSavedDescription(savedRow.description);
    } catch (err) {
      message.error((err as Error).message || "保存失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Flex vertical gap={12}>
      <div className="pb-scheme-head">
        <div>
          <Button type="link" icon={<ArrowLeftOutlined />} onClick={() => nav("/pushbroom/schemes")} style={{ paddingLeft: 0 }}>
            返回任务方案
          </Button>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {creating ? "新建任务方案" : allowEdit ? "编辑任务方案" : "查看任务方案"}
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ margin: "4px 0 0" }}>
            {creating
              ? "先带入当前全局参数。保存后单独成一套，不改全局参数，也不改已经提交的任务。点下面的节点，只改这一步。"
              : "只改这一套。已经提交的任务仍用提交时记下的参数。点下面的节点，只改这一步。"}
          </Typography.Paragraph>
          {!creating && seq != null ? (
            <Typography.Text type="secondary">方案 ID #{seq}</Typography.Text>
          ) : null}
        </div>
        {allowEdit && (
          <div className="pb-scheme-actions">
            <Button onClick={restoreDefaults} disabled={loading || saving}>
              全部恢复缺省
            </Button>
            <Button type="primary" disabled={!dirty || loading} loading={saving} onClick={() => void save()}>
              保存
            </Button>
          </div>
        )}
      </div>
      <Card size="small" className="pb-process-card">
        <div className="pb-scheme-meta">
          <div>
            <Typography.Text strong>方案名称</Typography.Text>
            <Input
              maxLength={64}
              placeholder="例如 城区精细"
              value={name}
              disabled={!allowEdit || loading}
              onChange={(e) => setName(e.target.value)}
            />
          </div>
          <div>
            <Typography.Text strong>说明</Typography.Text>
            <Input
              maxLength={200}
              placeholder="这套参数适合什么样的飞行"
              value={description}
              disabled={!allowEdit || loading}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
        </div>
      </Card>
      <ProcessWorkflow
        groups={catalog?.groups ?? []}
        values={values}
        loading={loading}
        disabled={!allowEdit}
        onChange={change}
      />
    </Flex>
  );
}
