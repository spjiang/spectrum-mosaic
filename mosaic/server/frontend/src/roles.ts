export const ROLE_LABEL: Record<string, string> = {
  admin: "系统管理员",
  configurator: "配置管理员",
  executor: "操作员",
  viewer: "只读用户",
};

export const ROLE_ORDER = ["admin", "configurator", "executor", "viewer"] as const;

export const ROLE_HINT: Record<string, string> = {
  admin: "拥有系统全部权限，可管理用户、配置、计算资源与处理任务。",
  executor: "可创建、暂停和删除处理任务，并查看处理方案与处理记录。",
  configurator: "可维护处理方案与系统配置，不可创建或管控处理任务。",
  viewer: "可查看处理方案与处理记录，不可修改配置或提交任务。",
};

export type MenuKey =
  | "execute"
  | "cull"
  | "incremental"
  | "pushbroom_workbench"
  | "pushbroom_guide"
  | "pushbroom_mounts"
  | "pushbroom_params"
  | "pushbroom_schemes"
  | "profiles"
  | "jobs"
  | "seam"
  | "worker"
  | "health"
  | "settings"
  | "inspect"
  | "users"
  | "roles"
  | "permissions"
  | "audit"
  | "cli";

export type MenuGroup = "框幅拼图" | "推扫拼图" | "文档中心" | "辅助工具" | "系统管理" | "组织管理";

export type MenuSubgroup = never;

/** 需要后端开关才出现的功能。关闭时菜单、角色和权限页都不列。 */
export type MenuFeature = "pushbroom";

export type MenuDef = {
  key: MenuKey;
  label: string;
  path: string;
  group: MenuGroup;
  sub?: MenuSubgroup;
  feature?: MenuFeature;
  roles: readonly string[];
  hint: string;
};

export type MenuGroupDef = {
  id: MenuGroup;
  siderKey: string;
  direct?: boolean;
  subgroups?: { id: MenuSubgroup; siderKey: string }[];
};

// siderKey 沿用旧值，用户已展开的菜单状态不受影响
export const MENU_GROUPS: MenuGroupDef[] = [
  { id: "框幅拼图", siderKey: "proc" },
  { id: "推扫拼图", siderKey: "pushbroom" },
  { id: "文档中心", siderKey: "docs" },
  { id: "辅助工具", siderKey: "tools" },
  { id: "系统管理", siderKey: "sys" },
  { id: "组织管理", siderKey: "rbac" },
];

export type Features = Partial<Record<MenuFeature, boolean>>;

export function menuAvailable(item: MenuDef, features: Features): boolean {
  return !item.feature || Boolean(features[item.feature]);
}

export function catalogFor(features: Features): MenuDef[] {
  return MENU_CATALOG.filter((item) => menuAvailable(item, features));
}

export const MENU_CATALOG: MenuDef[] = [
  { key: "execute", label: "提交任务", path: "/execute", group: "框幅拼图", roles: ["admin", "executor"], hint: "提交一次框幅正射和 DSM 任务" },
  { key: "cull", label: "照片删减", path: "/cull", group: "框幅拼图", roles: ["admin", "executor"], hint: "按航线把废曝光标成这次拼图不用，原始文件仍留在测区目录" },
  { key: "jobs", label: "任务记录", path: "/jobs", group: "框幅拼图", roles: ["admin", "configurator", "executor", "viewer"], hint: "查看框幅任务的进度、成果和历史" },
  { key: "profiles", label: "参数方案", path: "/profiles", group: "框幅拼图", roles: ["admin", "configurator", "executor", "viewer"], hint: "框幅任务使用的参数模板，和推扫的任务方案不是同一套" },
  { key: "seam", label: "拼接线", path: "/seam", group: "框幅拼图", roles: ["admin", "configurator", "executor", "viewer"], hint: "在已有正射成果上调整拼接线" },
  { key: "incremental", label: "增量测区", path: "/incremental", group: "框幅拼图", roles: ["admin", "executor"], hint: "按测区持续收片，并在同一条任务上增量拼图" },
  { key: "pushbroom_workbench", label: "架次任务", path: "/pushbroom", group: "推扫拼图", feature: "pushbroom", roles: ["admin", "executor"], hint: "选择架次、提交拼图、查看进度和下载成果" },
  { key: "pushbroom_schemes", label: "任务方案", path: "/pushbroom/schemes", group: "推扫拼图", feature: "pushbroom", roles: ["admin", "configurator", "executor"], hint: "推扫任务可选的参数模板。不选时用全局参数" },
  { key: "pushbroom_params", label: "全局参数", path: "/pushbroom/params", group: "推扫拼图", feature: "pushbroom", roles: ["admin", "configurator"], hint: "没选任务方案时使用的推扫参数，标定也用这组值" },
  { key: "pushbroom_mounts", label: "安装标定", path: "/pushbroom/mounts", group: "推扫拼图", feature: "pushbroom", roles: ["admin"], hint: "相机相对定位点的安装参数，拆装后重新标定" },
  { key: "cli", label: "框幅拼图手册", path: "/cli", group: "文档中心", roles: ["admin", "configurator", "executor", "viewer"], hint: "框幅正射的流程、算法与参数说明" },
  { key: "pushbroom_guide", label: "推扫拼图手册", path: "/pushbroom/guide", group: "文档中心", feature: "pushbroom", roles: ["admin", "executor"], hint: "用图说明推扫从架次到成果的每一步" },
  { key: "worker", label: "计算节点", path: "/worker", group: "系统管理", roles: ["admin"], hint: "监控计算进程与任务队列" },
  { key: "health", label: "系统监控", path: "/health", group: "系统管理", roles: ["admin"], hint: "查看数据库、消息队列与计算服务状态" },
  { key: "settings", label: "系统配置", path: "/settings", group: "系统管理", roles: ["admin", "configurator"], hint: "配置数据路径等运行参数" },
  { key: "inspect", label: "影像查看", path: "/inspect", group: "辅助工具", roles: ["admin", "configurator", "executor", "viewer"], hint: "上传 TIF / JPG，查看元数据与像元" },
  { key: "users", label: "用户管理", path: "/users", group: "组织管理", roles: ["admin"], hint: "维护账号、状态与角色分配" },
  { key: "roles", label: "角色管理", path: "/roles", group: "组织管理", roles: ["admin"], hint: "维护系统角色与授权用户" },
  { key: "permissions", label: "权限管理", path: "/permissions", group: "组织管理", roles: ["admin"], hint: "维护功能权限及授权角色" },
  { key: "audit", label: "操作审计", path: "/audit", group: "组织管理", roles: ["admin"], hint: "查看谁改了方案、谁提交或删除了任务" },
];

export function menuVisible(item: MenuDef, roles: string[]): boolean {
  if (roles.includes("admin")) return true;
  return item.roles.some((r) => roles.includes(r));
}

export function menusForRoles(roles: string[], mapping?: Record<string, string[]>, features: Features = {}): MenuDef[] {
  const catalog = catalogFor(features);
  if (roles.includes("admin")) return catalog;
  const keys = new Set<string>();
  for (const role of roles) {
    const granted = mapping?.[role] ?? MENU_CATALOG.filter((item) => item.roles.includes(role)).map((item) => item.key);
    for (const key of granted) keys.add(key);
  }
  return catalog.filter((item) => keys.has(item.key));
}

export function menusForRole(role: string, mapping?: Record<string, string[]>, features: Features = {}): MenuDef[] {
  return menusForRoles([role], mapping, features);
}

export function rolesForMenu(item: MenuDef, mapping?: Record<string, string[]>): string[] {
  return ROLE_ORDER.filter((role) => {
    if (role === "admin") return true;
    const granted = mapping?.[role] ?? item.roles;
    return granted.includes(item.key);
  });
}

export function primaryRole(roles: string[]): string | null {
  if (roles.includes("admin")) return "admin";
  if (roles.includes("configurator")) return "configurator";
  if (roles.includes("executor")) return "executor";
  if (roles.includes("viewer")) return "viewer";
  return roles[0] || null;
}

export function roleLabel(roles: string[]): string {
  const id = primaryRole(roles);
  return (id && ROLE_LABEL[id]) || "无角色";
}

export function canExecute(roles: string[]): boolean {
  return roles.includes("admin") || roles.includes("executor");
}

export function canConfigure(roles: string[]): boolean {
  return roles.includes("admin") || roles.includes("configurator");
}

export function canViewOps(roles: string[]): boolean {
  return roles.includes("admin");
}

export function canEditSettings(roles: string[]): boolean {
  return canConfigure(roles);
}

export function homePath(_roles: string[]): string {
  return "/";
}

export function rolesFromToken(token: string | null): string[] {
  if (!token) return [];
  try {
    const part = token.split(".")[1];
    if (!part) return [];
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
    const payload = JSON.parse(json);
    return Array.isArray(payload.roles) ? payload.roles.map(String) : [];
  } catch {
    return [];
  }
}
