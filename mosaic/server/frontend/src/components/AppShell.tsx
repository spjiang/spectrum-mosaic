import { Suspense, useMemo, useState, type ReactNode } from "react";
import { Layout, Menu, Progress, Button, Tooltip, Dropdown, Tag, Modal, Typography, Spin } from "antd";
import type { MenuProps } from "antd";
import {
  PlayCircleOutlined,
  ScissorOutlined,
  CloudUploadOutlined,
  ProfileOutlined,
  UnorderedListOutlined,
  BookOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  LogoutOutlined,
  UserOutlined,
  DownOutlined,
  CloudServerOutlined,
  HeartOutlined,
  SettingOutlined,
  FileSearchOutlined,
  InfoCircleOutlined,
  SafetyOutlined,
  TeamOutlined,
  AppstoreOutlined,
  ToolOutlined,
  AuditOutlined,
  EditOutlined,
  ScanOutlined,
  AimOutlined,
  SlidersOutlined,
  NodeIndexOutlined,
  ReadOutlined,
} from "@ant-design/icons";
import { Link, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth";
import { JobsProvider, useJobs } from "../jobsContext";
import HomePage from "../pages/Home";
import ExecutePage from "../pages/Execute";
import CullPage from "../pages/Cull";
import ProfilesListPage from "../pages/ProfilesList";
import ProfileEditPage from "../pages/ProfileEdit";
import JobsPage from "../pages/Jobs";
import AccuracyPage from "../pages/Accuracy";
import MosaicPage from "../pages/Mosaic";
import QualityPage from "../pages/Quality";
import SeamPage from "../pages/Seam";
import CliGuidePage from "../pages/CliGuide";
import HealthPage from "../pages/Health";
import WorkerPage from "../pages/Worker";
import SettingsPage from "../pages/Settings";
import InspectPage from "../pages/Inspect";
import UsersPage from "../pages/Users";
import RolesPage from "../pages/Roles";
import PermissionsPage from "../pages/Permissions";
import AuditPage from "../pages/Audit";
import IncrementalPage from "../pages/Incremental";
import AreasPage from "../pages/Areas";
import PushbroomWorkbenchPage from "../pages/pushbroom/workbench/PushbroomWorkbench";
import PushbroomGuidePage from "../pages/pushbroom/PushbroomGuide";
import PushbroomMountsPage from "../pages/pushbroom/mounts/PushbroomMounts";
import PushbroomParamsPage from "../pages/pushbroom/ProcessParams";
import PushbroomSchemesPage from "../pages/pushbroom/SchemesList";
import PushbroomSchemeEditPage from "../pages/pushbroom/SchemeEdit";
import { PRODUCT, PRODUCT_TITLE } from "../product";
import {
  canConfigure,
  homePath,
  menusForRoles,
  roleLabel,
  MENU_GROUPS,
  type MenuGroup,
  type MenuKey,
} from "../roles";
import { useRbac } from "../rbac";
import BrandMark from "./BrandMark";
import { formatNo } from "../ids";

const { Sider, Header, Content } = Layout;

const TITLE: Record<string, string> = {
  home: "首页",
  execute: "提交任务",
  cull: "照片删减",
  incremental: "增量测区",
  pushbroom_workbench: "架次任务",
  pushbroom_guide: "推扫拼图手册",
  pushbroom_mounts: "安装标定",
  pushbroom_params: "全局参数",
  pushbroom_schemes: "任务方案",
  profiles: "参数方案",
  jobs: "任务记录",
  seam: "拼接线",
  worker: "计算节点",
  health: "系统监控",
  settings: "系统配置",
  inspect: "影像查看",
  users: "用户管理",
  roles: "角色管理",
  permissions: "权限管理",
  cli: "框幅拼图手册",
  audit: "操作审计",
};

const MENU_ICON: Record<MenuKey, ReactNode> = {
  execute: <PlayCircleOutlined />,
  cull: <ScissorOutlined />,
  incremental: <CloudUploadOutlined />,
  pushbroom_workbench: <ScanOutlined />,
  pushbroom_guide: <NodeIndexOutlined />,
  pushbroom_mounts: <AimOutlined />,
  pushbroom_params: <SlidersOutlined />,
  pushbroom_schemes: <ProfileOutlined />,
  profiles: <ProfileOutlined />,
  jobs: <UnorderedListOutlined />,
  seam: <EditOutlined />,
  worker: <CloudServerOutlined />,
  health: <HeartOutlined />,
  settings: <SettingOutlined />,
  inspect: <FileSearchOutlined />,
  users: <UserOutlined />,
  roles: <TeamOutlined />,
  permissions: <SafetyOutlined />,
  cli: <BookOutlined />,
  audit: <AuditOutlined />,
};

const GROUP_ICON: Record<MenuGroup, ReactNode> = {
  框幅拼图: <AppstoreOutlined />,
  推扫拼图: <ScanOutlined />,
  文档中心: <ReadOutlined />,
  辅助工具: <ToolOutlined />,
  系统管理: <SettingOutlined />,
  组织管理: <TeamOutlined />,
};

export default function AppShell() {
  const { token, logout, username, roles } = useAuth();
  if (!token) return <Navigate to="/login" replace />;
  return (
    <JobsProvider>
      <AppShellBody logout={logout} username={username} roles={roles} />
    </JobsProvider>
  );
}

function Guard({ allow, children }: { allow: boolean; children: React.ReactNode }) {
  const { roles } = useAuth();
  if (!allow) return <Navigate to={homePath(roles)} replace />;
  return <>{children}</>;
}

function FeatureLoading() {
  return (
    <div style={{ display: "flex", justifyContent: "center", padding: 48 }}>
      <Spin />
    </div>
  );
}

/** 推扫菜单取决于后端开关，开关读到之前不跳转也不渲染。 */
function FeatureGuard({ allow, children }: { allow: boolean; children: React.ReactNode }) {
  const { ready } = useRbac();
  if (!ready) return <FeatureLoading />;
  return (
    <Suspense fallback={<FeatureLoading />}>
      <Guard allow={allow}>{children}</Guard>
    </Suspense>
  );
}

/** 旧的推扫记录地址：带上 ?job= 跳到工作台，工作台按任务找到架次。 */
function LegacyPushbroomJobs() {
  const { search } = useLocation();
  return <Navigate to={`/pushbroom${search}`} replace />;
}

function AppShellBody({
  logout,
  username,
  roles,
}: {
  logout: () => void;
  username: string | null;
  roles: string[];
}) {
  const loc = useLocation();
  const nav = useNavigate();
  const [collapsed, setCollapsed] = useState(false);
  const [about, setAbout] = useState(false);
  const [openKeys, setOpenKeys] = useState<string[]>(
    MENU_GROUPS.filter((g) => !g.direct).flatMap((g) => [g.siderKey, ...(g.subgroups || []).map((s) => s.siderKey)]),
  );
  const { activeJob } = useJobs();
  const { mapping, features } = useRbac();
  const conf = canConfigure(roles);
  const visibleMenus = useMemo(() => menusForRoles(roles, mapping, features), [roles, mapping, features]);
  const canMenu = (id: string) => visibleMenus.some((m) => m.key === id);

  const onHome = loc.pathname === "/";
  const top = onHome ? "home" : loc.pathname.split("/")[1] || "home";
  // 推扫：/pushbroom 是工作台，/pushbroom/guide 是过程说明，/pushbroom/mounts 是安装配置
  const pushbroomPage = loc.pathname.split("/")[2];
  const key =
    top === "pushbroom"
      ? pushbroomPage === "mounts"
        ? "pushbroom_mounts"
        : pushbroomPage === "params"
          ? "pushbroom_params"
          : pushbroomPage === "schemes"
            ? "pushbroom_schemes"
        : pushbroomPage === "guide"
          ? "pushbroom_guide"
          : "pushbroom_workbench"
      : top;
  const pageTitle =
    key === "pushbroom_schemes" && loc.pathname.endsWith("/new")
      ? "新建任务方案"
      : key === "pushbroom_schemes" && loc.pathname !== "/pushbroom/schemes"
        ? "编辑任务方案"
    : key === "profiles" && loc.pathname.includes("/edit")
      ? "编辑参数方案"
      : key === "profiles" && loc.pathname.includes("/new")
        ? "新建参数方案"
        : key === "incremental" && loc.pathname !== "/incremental"
          ? "测区收片"
          : key === "jobs" && loc.pathname.includes("/accuracy")
            ? "精度验收"
            : key === "jobs" && loc.pathname.includes("/mosaic")
              ? "拼图影像"
              : key === "jobs" && loc.pathname.includes("/quality")
                ? "质量报告"
            : TITLE[key] || PRODUCT.name;

  const menuItems = useMemo(() => {
    const visible = visibleMenus;
    const toItem = (m: (typeof visible)[number]) => ({
      key: m.key,
      icon: MENU_ICON[m.key],
      label: <Link to={m.path}>{m.label}</Link>,
    });
    const items: MenuProps["items"] = [];
    for (const group of MENU_GROUPS) {
      const own = visible.filter((m) => m.group === group.id);
      const children: NonNullable<MenuProps["items"]> = own.filter((m) => !m.sub).map(toItem);
      for (const sub of group.subgroups || []) {
        const subItems = own.filter((m) => m.sub === sub.id).map(toItem);
        if (subItems.length) children.push({ key: sub.siderKey, label: sub.id, children: subItems });
      }
      if (!children.length) continue;
      if (group.direct) {
        items.push(...children);
        continue;
      }
      items.push({
        key: group.siderKey,
        icon: GROUP_ICON[group.id],
        label: group.id,
        children,
      });
    }
    return items;
  }, [visibleMenus]);

  const userMenuItems: MenuProps["items"] = useMemo(
    () => [
      { key: "about", icon: <InfoCircleOutlined />, label: "关于" },
      { type: "divider" },
      { key: "logout", icon: <LogoutOutlined />, label: "退出登录", danger: true },
    ],
    []
  );

  return (
    <Layout className="mosaic-shell">
      <Sider
        className="mosaic-sider"
        collapsible
        collapsed={collapsed}
        trigger={null}
        width={248}
        collapsedWidth={80}
      >
        <Link to="/" className={`mosaic-brand${collapsed ? " is-collapsed" : ""}`}>
          <BrandMark className="mosaic-brand-mark" size={collapsed ? 40 : 44} />
          {!collapsed && (
            <div className="mosaic-brand-copy">
              <div className="mosaic-brand-text">{PRODUCT.name}</div>
              <span className="mosaic-brand-sub">{PRODUCT.tagline}</span>
            </div>
          )}
        </Link>
        <Menu
          className="mosaic-sider-menu"
          mode="inline"
          selectedKeys={[key]}
          openKeys={collapsed ? [] : openKeys}
          onOpenChange={setOpenKeys}
          items={menuItems}
        />
      </Sider>
      <Layout>
        <Header className="mosaic-header">
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <Button
              type="text"
              icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
              onClick={() => setCollapsed((c) => !c)}
            />
            <div className="mosaic-header-title">
              <span className="mosaic-header-title-main">{pageTitle}</span>
              <span className="mosaic-header-title-sub">{PRODUCT_TITLE}</span>
            </div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 18 }}>
            {activeJob && (
              <Tooltip title={`${activeJob.status} · ${activeJob.message || ""}`}>
                <div
                  style={{ minWidth: 140, cursor: "pointer" }}
                  onClick={() => nav(`/execute?job=${activeJob.id}`)}
                >
                  <div style={{ color: "var(--mosaic-muted)", fontSize: 11, marginBottom: 2 }}>
                    任务 {formatNo(activeJob.seq, String(activeJob.id).slice(0, 8))}
                  </div>
                  <Progress
                    percent={Math.round(activeJob.global_percent || 0)}
                    size="small"
                    status={
                      activeJob.status === "failed"
                        ? "exception"
                        : activeJob.status === "paused"
                          ? "normal"
                          : "active"
                    }
                    showInfo
                  />
                </div>
              </Tooltip>
            )}
            <Dropdown
              menu={{
                items: userMenuItems,
                onClick: ({ key: k }) => {
                  if (k === "logout") logout();
                  if (k === "about") setAbout(true);
                },
              }}
              placement="bottomRight"
              trigger={["click"]}
            >
              <Button type="text" className="mosaic-user-trigger">
                <UserOutlined />
                <span>{username || "用户"}</span>
                <Tag className="mosaic-role-tag">{roleLabel(roles)}</Tag>
                <DownOutlined style={{ fontSize: 10 }} />
              </Button>
            </Dropdown>
          </div>
        </Header>
        <Content className="mosaic-content">
          <Routes>
            <Route path="/" element={<HomePage />} />
            <Route path="/execute" element={<ExecutePage />} />
            <Route
              path="/cull"
              element={
                <Guard allow={canMenu("cull")}>
                  <CullPage />
                </Guard>
              }
            />
            <Route
              path="/incremental"
              element={
                <Guard allow={canMenu("incremental")}>
                  <AreasPage />
                </Guard>
              }
            />
            <Route
              path="/incremental/:id"
              element={
                <Guard allow={canMenu("incremental")}>
                  <IncrementalPage />
                </Guard>
              }
            />
            <Route
              path="/pushbroom"
              element={
                <FeatureGuard allow={canMenu("pushbroom_workbench")}>
                  <PushbroomWorkbenchPage />
                </FeatureGuard>
              }
            />
            <Route
              path="/pushbroom/guide"
              element={
                <FeatureGuard allow={canMenu("pushbroom_guide")}>
                  <PushbroomGuidePage />
                </FeatureGuard>
              }
            />
            <Route path="/pushbroom/new" element={<Navigate to="/pushbroom" replace />} />
            <Route path="/pushbroom/jobs" element={<LegacyPushbroomJobs />} />
            <Route
              path="/pushbroom/mounts"
              element={
                <FeatureGuard allow={canMenu("pushbroom_mounts")}>
                  <PushbroomMountsPage />
                </FeatureGuard>
              }
            />
            <Route path="/pushbroom/calibration" element={<Navigate to="/pushbroom/mounts" replace />} />
            <Route
              path="/pushbroom/params"
              element={
                <FeatureGuard allow={canMenu("pushbroom_params")}>
                  <PushbroomParamsPage />
                </FeatureGuard>
              }
            />
            <Route
              path="/pushbroom/schemes"
              element={
                <FeatureGuard allow={canMenu("pushbroom_schemes")}>
                  <PushbroomSchemesPage />
                </FeatureGuard>
              }
            />
            <Route
              path="/pushbroom/schemes/new"
              element={
                <FeatureGuard allow={canMenu("pushbroom_schemes") && conf}>
                  <PushbroomSchemeEditPage />
                </FeatureGuard>
              }
            />
            <Route
              path="/pushbroom/schemes/:id"
              element={
                <FeatureGuard allow={canMenu("pushbroom_schemes")}>
                  <PushbroomSchemeEditPage />
                </FeatureGuard>
              }
            />
            <Route path="/profiles" element={<ProfilesListPage />} />
            <Route
              path="/profiles/new"
              element={
                <Guard allow={conf}>
                  <ProfileEditPage />
                </Guard>
              }
            />
            <Route path="/profiles/:id/edit" element={<ProfileEditPage />} />
            <Route path="/jobs" element={<JobsPage />} />
            <Route path="/jobs/:id/accuracy" element={<AccuracyPage />} />
            <Route path="/jobs/:id/mosaic" element={<MosaicPage />} />
            <Route path="/jobs/:id/quality" element={<QualityPage />} />
            <Route
              path="/seam"
              element={
                <Guard allow={canMenu("seam")}>
                  <SeamPage />
                </Guard>
              }
            />
            <Route
              path="/worker"
              element={
                <Guard allow={canMenu("worker")}>
                  <WorkerPage />
                </Guard>
              }
            />
            <Route
              path="/health"
              element={
                <Guard allow={canMenu("health")}>
                  <HealthPage />
                </Guard>
              }
            />
            <Route
              path="/inspect"
              element={
                <Guard allow={canMenu("inspect")}>
                  <InspectPage />
                </Guard>
              }
            />
            <Route
              path="/settings"
              element={
                <Guard allow={canMenu("settings")}>
                  <SettingsPage />
                </Guard>
              }
            />
            <Route
              path="/users"
              element={
                <Guard allow={canMenu("users")}>
                  <UsersPage />
                </Guard>
              }
            />
            <Route
              path="/roles"
              element={
                <Guard allow={canMenu("roles")}>
                  <RolesPage />
                </Guard>
              }
            />
            <Route
              path="/permissions"
              element={
                <Guard allow={canMenu("permissions")}>
                  <PermissionsPage />
                </Guard>
              }
            />
            <Route
              path="/audit"
              element={
                <Guard allow={canMenu("audit")}>
                  <AuditPage />
                </Guard>
              }
            />
            <Route path="/access" element={<Navigate to="/users" replace />} />
            <Route
              path="/cli"
              element={
                <Guard allow={canMenu("cli")}>
                  <CliGuidePage />
                </Guard>
              }
            />
            <Route path="*" element={<Navigate to={homePath(roles)} replace />} />
          </Routes>
        </Content>
      </Layout>
      <Modal
        open={about}
        onCancel={() => setAbout(false)}
        footer={null}
        title="关于"
        centered
      >
        <div style={{ display: "flex", alignItems: "center", gap: 14, marginBottom: 12 }}>
          <BrandMark size={48} />
          <div>
            <Typography.Title level={4} style={{ margin: 0, letterSpacing: "0.12em" }}>
              {PRODUCT.name}
            </Typography.Title>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              {PRODUCT.tagline} · 版本 {PRODUCT.version}
            </Typography.Paragraph>
          </div>
        </div>
        <Typography.Paragraph style={{ marginBottom: 8 }}>
          当前登录：{username || "—"}（{roleLabel(roles)}）
        </Typography.Paragraph>
        <Typography.Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
          {PRODUCT.copyright}
        </Typography.Paragraph>
      </Modal>
    </Layout>
  );
}
