import { useEffect, useState } from "react";
import {
  FileOutlined,
  FolderOpenOutlined,
  FolderOutlined,
  RightOutlined,
  UpOutlined,
} from "@ant-design/icons";
import { Button, Empty, Input, Modal, Spin, Typography } from "antd";
import { api } from "../api";

type DirItem = { name: string; path: string; has_children: boolean };
type FileItem = { name: string; path: string };

type DirListing = {
  path: string;
  parent: string | null;
  root: string;
  dirs: DirItem[];
  files: FileItem[];
  n_files: number;
  truncated: boolean;
  files_truncated: boolean;
};

function crumbs(path: string, root: string) {
  const base = root.replace(/\/+$/, "");
  const current = path.replace(/\/+$/, "") || base;
  const items = [{ name: base.split("/").filter(Boolean).slice(-1)[0] || base, path: base }];
  if (current === base || !current.startsWith(base + "/")) return items;
  const rest = current.slice(base.length + 1).split("/").filter(Boolean);
  let walk = base;
  for (const name of rest) {
    walk = `${walk}/${name}`;
    items.push({ name, path: walk });
  }
  return items;
}

export default function DirPicker({
  value,
  disabled,
  onChange,
  onPick,
  kind = "input",
  source = "frame",
  title,
  placeholder,
}: {
  value?: string;
  disabled?: boolean;
  onChange?: (path: string) => void;
  onPick?: (path: string) => void;
  kind?: "input" | "output";
  source?: "frame" | "pushbroom";
  title?: string;
  placeholder?: string;
}) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [listing, setListing] = useState<DirListing | null>(null);
  const current = value || "";
  const modalTitle =
    title || (source === "pushbroom" ? "选择架次目录" : kind === "output" ? "选择成果目录" : "选择测区目录");
  const inputPlaceholder =
    placeholder || (source === "pushbroom" ? "选择架次目录" : kind === "output" ? "选择成果目录" : "选择已挂载的测区目录");

  async function loadDirs(path: string) {
    return source === "pushbroom" ? api.pushbroomDirs(path) : api.frameDirs(path, kind);
  }

  async function browse(path: string) {
    setLoading(true);
    setError("");
    try {
      const data = await loadDirs(path);
      setListing(data);
    } catch (err) {
      if (path) {
        try {
          const data = await loadDirs("");
          setListing(data);
          setError("");
          return;
        } catch {
          /* 根目录也读不到时，显示原来的错误 */
        }
      }
      setListing(null);
      setError(String((err as Error).message || err));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    if (!open) return;
    browse(current.trim()).catch(() => undefined);
  }, [open, kind, source]);

  const trail = listing ? crumbs(listing.path, listing.root) : [];
  const empty = Boolean(listing && listing.dirs.length === 0 && listing.files.length === 0);

  function choose(path: string) {
    onChange?.(path);
    onPick?.(path);
    setOpen(false);
  }

  return (
    <>
      <Input
        value={current}
        disabled={disabled}
        placeholder={inputPlaceholder}
        suffix={
          <button
            type="button"
            className="dir-picker-open"
            disabled={disabled}
            aria-label="打开目录选择"
            onClick={(event) => {
              event.preventDefault();
              event.stopPropagation();
              if (!disabled) setOpen(true);
            }}
          >
            <FolderOpenOutlined />
          </button>
        }
        onChange={(event) => onChange?.(event.target.value)}
        onPressEnter={() => onPick?.(current)}
        onClick={() => {
          if (!disabled) setOpen(true);
        }}
      />
      <Modal
        title={modalTitle}
        open={open}
        onCancel={() => setOpen(false)}
        width={720}
        zIndex={1100}
        destroyOnClose
        footer={[
          <Button key="cancel" onClick={() => setOpen(false)}>
            取消
          </Button>,
          <Button
            key="use"
            type="primary"
            disabled={!listing?.path || loading}
            onClick={() => {
              if (!listing?.path) return;
              choose(listing.path);
            }}
          >
            使用此目录
          </Button>,
        ]}
      >
        <div className="dir-picker-panel is-modal">
          <div className="dir-picker-bar">
            <Button
              size="small"
              icon={<UpOutlined />}
              disabled={!listing?.parent || loading}
              onClick={() => listing?.parent && browse(listing.parent)}
            >
              上一级
            </Button>
            <div className="dir-picker-crumbs">
              {trail.map((item, index) => (
                <button
                  key={item.path}
                  type="button"
                  className={index === trail.length - 1 ? "is-current" : ""}
                  onClick={() => browse(item.path)}
                >
                  {index > 0 ? <span>/</span> : null}
                  {item.name}
                </button>
              ))}
            </div>
          </div>
          <div className="dir-picker-list">
            {loading ? (
              <div className="dir-picker-status">
                <Spin size="small" /> 正在读取目录
              </div>
            ) : error ? (
              <div className="dir-picker-status is-error">{error}</div>
            ) : empty ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这一层没有下级目录或文件" />
            ) : (
              <>
                {listing?.dirs.map((item) => (
                  <button key={item.path} type="button" className="dir-picker-item" onClick={() => browse(item.path)}>
                    {item.has_children ? <FolderOpenOutlined /> : <FolderOutlined />}
                    <span>{item.name}</span>
                    {item.has_children ? <RightOutlined /> : null}
                  </button>
                ))}
                {listing?.files.map((item) => (
                  <div key={item.path} className="dir-picker-item is-file">
                    <FileOutlined />
                    <span>{item.name}</span>
                  </div>
                ))}
              </>
            )}
          </div>
          {listing?.truncated || listing?.files_truncated ? (
            <Typography.Text type="secondary" className="dir-picker-note">
              {listing.truncated ? "目录较多，这里只列出前面一部分。" : null}
              {listing.files_truncated ? `文件共 ${listing.n_files} 个，这里只列出前面一部分。` : null}
            </Typography.Text>
          ) : listing && listing.n_files > 0 ? (
            <Typography.Text type="secondary" className="dir-picker-note">
              这一层有 {listing.dirs.length} 个目录、{listing.n_files} 个文件。
            </Typography.Text>
          ) : null}
          <Typography.Text type="secondary" className="dir-picker-note">
            只显示当前账号可以使用的目录。
          </Typography.Text>
          <div className="dir-picker-foot">
            <Typography.Text type="secondary" ellipsis={{ tooltip: listing?.path }}>
              {listing?.path || modalTitle}
            </Typography.Text>
          </div>
        </div>
      </Modal>
    </>
  );
}
