import { Card, InputNumber, Spin } from "antd";
import FieldHelp from "../../components/FieldHelp";
import type { PushbroomProcessField } from "../../api";

export function sameProcessValues(a: Record<string, number>, b: Record<string, number>): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const key of keys) {
    if (Number(a[key]) !== Number(b[key])) return false;
  }
  return true;
}

function fieldHelp(field: PushbroomProcessField): string {
  const unit = field.unit ? field.unit : "";
  return `${field.help} 允许 ${field.min}–${field.max}${unit ? ` ${unit}` : ""}，缺省 ${field.default}。`;
}

function FieldEditor({
  field,
  value,
  disabled,
  onChange,
}: {
  field: PushbroomProcessField;
  value: number;
  disabled?: boolean;
  onChange: (key: string, value: number) => void;
}) {
  const changed = value !== field.default;
  return (
    <div className={changed ? "pb-process-field is-changed" : "pb-process-field"}>
      <span className="pb-process-label">
        <FieldHelp label={field.label} help={fieldHelp(field)} />
        {field.unit ? <span className="pb-process-unit">{field.unit}</span> : null}
      </span>
      <span className="pb-process-value">
        <InputNumber
          value={value}
          min={field.min}
          max={field.max}
          step={field.step}
          precision={field.integer ? 0 : undefined}
          disabled={disabled}
          onChange={(next) => {
            if (next == null) return;
            onChange(field.key, field.integer ? Math.round(next) : next);
          }}
        />
        {changed && !disabled ? (
          <button type="button" className="pb-process-reset" onClick={() => onChange(field.key, field.default)}>
            恢复缺省 {field.default}
          </button>
        ) : null}
      </span>
    </div>
  );
}

/** 推扫处理参数的分组表单。参数配置和处理方案共用。 */
export default function ProcessFieldGrid({
  groups,
  values,
  loading,
  disabled,
  onChange,
}: {
  groups: { id: string; title: string; fields: PushbroomProcessField[] }[];
  values: Record<string, number>;
  loading?: boolean;
  disabled?: boolean;
  onChange: (key: string, value: number) => void;
}) {
  if (loading) {
    return (
      <div style={{ padding: 48, textAlign: "center" }}>
        <Spin />
      </div>
    );
  }
  return (
    <>
      {groups.map((group) => (
        <Card key={group.id} title={group.title} className="pb-process-card" size="small">
          <div className="pb-process-grid">
            {group.fields.map((field) => (
              <FieldEditor
                key={field.key}
                field={field}
                value={values[field.key] ?? field.value}
                disabled={disabled}
                onChange={onChange}
              />
            ))}
          </div>
        </Card>
      ))}
    </>
  );
}
