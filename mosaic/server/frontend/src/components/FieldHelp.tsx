import { Tooltip, Typography } from "antd";
import { QuestionCircleOutlined } from "@ant-design/icons";

/** 表单项标签旁问号：悬停或点击显示说明 */
export default function FieldHelp({ label, help }: { label: string; help: string }) {
  return (
    <span className="title-with-help">
      <Typography.Text>{label}</Typography.Text>
      <Tooltip
        trigger={["hover", "click"]}
        placement="bottomLeft"
        getPopupContainer={() => document.body}
        title={<span style={{ display: "inline-block", maxWidth: 400 }}>{help}</span>}
      >
        <button
          type="button"
          className="param-help-btn"
          aria-label={`${label}说明`}
          onClick={(event) => {
            event.preventDefault();
            event.stopPropagation();
          }}
        >
          <QuestionCircleOutlined />
        </button>
      </Tooltip>
    </span>
  );
}