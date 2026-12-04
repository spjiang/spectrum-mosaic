import { useEffect, useState } from "react";
import { Button, Flex, Popconfirm, Table, Tag, Typography, message } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { useNavigate } from "react-router-dom";
import { api, type PushbroomScheme } from "../../api";
import { useAuth } from "../../auth";
import { formatJobDateTime } from "../../jobTime";
import { canConfigure } from "../../roles";

/** 推扫处理方案列表。和框幅的处理方案不是同一套数据。 */
export default function SchemesListPage() {
  const nav = useNavigate();
  const { roles } = useAuth();
  const allowEdit = canConfigure(roles);
  const [rows, setRows] = useState<PushbroomScheme[]>([]);
  const [loading, setLoading] = useState(true);

  function reload() {
    setLoading(true);
    api
      .pushbroomSchemes()
      .then(setRows)
      .catch((err: Error) => message.error(err.message || "读取任务方案失败"))
      .finally(() => setLoading(false));
  }

  useEffect(() => {
    reload();
  }, []);

  async function remove(row: PushbroomScheme) {
    try {
      await api.pushbroomDeleteScheme(row.id);
      message.success(`已删除 ${row.name}`);
      reload();
    } catch (err) {
      message.error((err as Error).message || "删除失败");
    }
  }

  return (
    <Flex vertical gap={16}>
      <Flex justify="space-between" align="flex-start" gap={16} wrap>
        <div>
          <Typography.Title level={4} style={{ marginTop: 0 }}>
            任务方案
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
            每套方案保存一份推扫参数。提交拼图时可以选一套；不选就用全局参数。改方案不会改已经提交的任务，也不会改全局参数。
          </Typography.Paragraph>
        </div>
        {allowEdit && (
          <Button type="primary" icon={<PlusOutlined />} onClick={() => nav("/pushbroom/schemes/new")}>
            新建方案
          </Button>
        )}
      </Flex>
      <Table
        rowKey="id"
        loading={loading}
        dataSource={rows}
        pagination={false}
        locale={{ emptyText: "还没有任务方案。不选方案时，拼图使用全局参数。" }}
        columns={[
          {
            title: "方案 ID",
            dataIndex: "seq",
            width: 96,
            render: (seq: number) => <Typography.Text strong>#{seq}</Typography.Text>,
          },
          {
            title: "名称",
            dataIndex: "name",
            width: 220,
            render: (text: string, row: PushbroomScheme) => (
              <span className="pb-scheme-name">
                <span>{text}</span>
                {!row.created_by && <Tag>内置</Tag>}
              </span>
            ),
          },
          { title: "说明", dataIndex: "description", render: (text: string) => text || "—" },
          { title: "更新", dataIndex: "updated_at", width: 180, render: (text: string | null) => formatJobDateTime(text) },
          {
            title: "",
            width: 160,
            render: (_: unknown, row: PushbroomScheme) =>
              allowEdit ? (
                <Flex gap={4}>
                  <Button type="link" size="small" onClick={() => nav(`/pushbroom/schemes/${row.id}`)}>
                    编辑
                  </Button>
                  <Popconfirm title={`删除「${row.name}」？已提交的任务不受影响。`} onConfirm={() => void remove(row)}>
                    <Button type="link" size="small" danger>
                      删除
                    </Button>
                  </Popconfirm>
                </Flex>
              ) : (
                <Button type="link" size="small" onClick={() => nav(`/pushbroom/schemes/${row.id}`)}>
                  查看
                </Button>
              ),
          },
        ]}
      />
    </Flex>
  );
}
