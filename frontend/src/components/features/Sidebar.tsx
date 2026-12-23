"use client";

import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import Image from "next/image";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  LayoutDashboard,
  ListTree,
  Layers,
  FlaskConical,
  Pickaxe,
  BarChart3,
  Building2,
  Users,
  FolderKanban,
  KeyRound,
  Sparkles,
  CreditCard,
  ChevronLeft,
  ChevronRight,
  ArrowLeft,
  Settings,
  SlidersHorizontal,
  LogOut,
  Book,
  Bug,
  ChevronsUpDown,
  CircleUser,
  Plus,
  Mail,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { cn } from "@/lib/utils/cn";
import { useAuth } from "@/components/providers/AuthProvider";
import { useOrganization } from "@/components/providers/OrganizationProvider";
import { useOrgId, useResolvedProjectId } from "@/hooks/useNavigation";
import { DOCS_URL, STORAGE_KEYS } from "@/lib/utils/constants";
import { createOrganization } from "@/lib/api/organizations";
import { getSubscription } from "@/lib/api/subscriptions";
import { SubscriptionPlan } from "@/lib/api/enums";
import { queryKeys } from "@/lib/query/keys";
import { extractErrorMessage } from "@/lib/api/client";
import { useToast } from "@/components/providers/ToastProvider";
import { FormDialog } from "@/components/common/FormDialog";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import * as Tooltip from "@radix-ui/react-tooltip";
import * as DropdownMenu from "@radix-ui/react-dropdown-menu";

const STORAGE_KEY = "pandaprobe_sidebar_collapsed";
const ORG_SETTINGS_LABEL = "Settings";

function subscribeToMobile(onChange: () => void) {
  const query = window.matchMedia("(max-width: 639px)");
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}
const getIsMobile = () => window.matchMedia("(max-width: 639px)").matches;
const getServerIsMobile = () => false;

interface NavItem {
  label: string;
  href: string;
  icon: React.ReactNode;
  exact?: boolean;
}

function NavLink({
  item,
  collapsed,
  active,
}: {
  item: NavItem;
  collapsed: boolean;
  active: boolean;
}) {
  const link = (
    <Link
      href={item.href}
      className={cn(
        "flex items-center gap-3 px-3 py-2 text-sm font-mono transition-colors duration-150",
        active
          ? "bg-surface-hi text-primary border-l-2 border-primary"
          : "text-text-dim hover:text-text hover:bg-surface-hi border-l-2 border-transparent",
        collapsed && "justify-center px-2",
      )}
    >
      {item.icon}
      {!collapsed && <span className="truncate">{item.label}</span>}
    </Link>
  );

  if (collapsed) {
    return (
      <Tooltip.Root>
        <Tooltip.Trigger asChild>{link}</Tooltip.Trigger>
        <Tooltip.Portal>
          <Tooltip.Content
            side="right"
            sideOffset={8}
            className="z-50 bg-surface border border-border px-2 py-1 text-xs font-mono text-text"
          >
            {item.label}
          </Tooltip.Content>
        </Tooltip.Portal>
      </Tooltip.Root>
    );
  }
  return link;
}

function SettingsBackButton({
  label,
  collapsed,
  onClick,
}: {
  label: string;
  collapsed: boolean;
  onClick: () => void;
}) {
  const btn = (
    <Button
      variant="ghost"
      aria-label={label}
      onClick={onClick}
      className={cn(
        "w-full justify-start gap-3 px-3 py-2 text-primary",
        collapsed && "justify-center px-2",
      )}
    >
      <ArrowLeft className="h-4 w-4" />
      {!collapsed && <span>{label}</span>}
    </Button>
  );

  if (collapsed) {
    return (
      <Tooltip.Root>
        <Tooltip.Trigger asChild>{btn}</Tooltip.Trigger>
        <Tooltip.Portal>
          <Tooltip.Content
            side="right"
            sideOffset={8}
            className="z-50 bg-surface border border-border px-2 py-1 text-xs font-mono text-text"
          >
            {label}
          </Tooltip.Content>
        </Tooltip.Portal>
      </Tooltip.Root>
    );
  }
  return btn;
}

function SwitcherDropdown({
  label,
  icon,
  items,
  activeId,
  onSelect,
  collapsed,
  side = "right",
  footerAction,
}: {
  label: string;
  icon: React.ReactNode;
  items: { id: string; name: string }[];
  activeId: string | null;
  onSelect: (id: string) => void;
  collapsed: boolean;
  side?: "right" | "bottom";
  footerAction?: { label: string; icon: React.ReactNode; onSelect: () => void };
}) {
  // Radix restores focus even when a click on the trigger dismisses the modal menu.
  const [pointerDismissed, setPointerDismissed] = useState(false);
  const trigger = (
    <DropdownMenu.Trigger
      onBlur={() => setPointerDismissed(false)}
      className={cn(
        "flex w-full items-center gap-3 px-3 py-2 text-sm font-mono transition-colors duration-150",
        "text-text hover:bg-surface-hi",
        pointerDismissed && "outline-none",
        collapsed && "justify-center px-2",
      )}
    >
      {icon}
      {!collapsed && (
        <>
          <span className="flex-1 truncate text-left">{label}</span>
          <ChevronsUpDown className="h-4 w-4 flex-shrink-0 text-text-muted" />
        </>
      )}
    </DropdownMenu.Trigger>
  );

  return (
    <DropdownMenu.Root>
      {collapsed ? (
        <Tooltip.Root>
          <Tooltip.Trigger asChild>{trigger}</Tooltip.Trigger>
          <Tooltip.Portal>
            <Tooltip.Content
              side="right"
              sideOffset={8}
              className="z-50 bg-surface border border-border px-2 py-1 text-xs font-mono text-text"
            >
              {label}
            </Tooltip.Content>
          </Tooltip.Portal>
        </Tooltip.Root>
      ) : (
        trigger
      )}
      <DropdownMenu.Portal>
        <DropdownMenu.Content
          side={side}
          align="start"
          sideOffset={side === "right" ? 8 : 4}
          onPointerDownOutside={({ detail }) => {
            const { button, ctrlKey } = detail.originalEvent;
            setPointerDismissed(button === 0 && !ctrlKey);
          }}
          className="z-50 min-w-[200px] max-h-[300px] overflow-y-auto bg-surface border border-border p-1 shadow-lg"
        >
          {items.map((item) => (
            <DropdownMenu.Item
              key={item.id}
              className={cn(
                "flex items-center px-2 py-1.5 text-xs font-mono cursor-pointer outline-none",
                item.id === activeId
                  ? "text-primary bg-surface-hi"
                  : "text-text-dim hover:text-text hover:bg-surface-hi",
              )}
              onSelect={() => onSelect(item.id)}
            >
              {item.name}
            </DropdownMenu.Item>
          ))}
          {footerAction && (
            <>
              <DropdownMenu.Separator className="my-1 mx-1 border-t border-divider" />
              <DropdownMenu.Item
                className="flex items-center gap-2 px-2 py-1.5 text-xs font-mono text-text-muted hover:text-text hover:bg-surface-hi cursor-pointer outline-none"
                onSelect={footerAction.onSelect}
              >
                {footerAction.icon}
                {footerAction.label}
              </DropdownMenu.Item>
            </>
          )}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}

export function Sidebar() {
  const pathname = usePathname();
  const router = useRouter();
  const { signOut, authEnabled, user } = useAuth();
  const { organizations, currentOrg, projects, refetchOrgs } =
    useOrganization();
  const { toast } = useToast();
  const rawOrgId = useOrgId();
  // Fallback for pages outside /org/[orgId] (e.g. /settings/account)
  const orgId = useMemo(() => {
    if (rawOrgId) return rawOrgId;
    if (typeof window !== "undefined") {
      const stored = localStorage.getItem(STORAGE_KEYS.orgId);
      if (stored) return stored;
    }
    return organizations[0]?.id ?? "";
  }, [rawOrgId, organizations]);
  const resolvedProjectId = useResolvedProjectId(projects);
  const activeOrg =
    currentOrg ?? organizations.find((o) => o.id === orgId) ?? null;

  const [desktopCollapsed, setCollapsed] = useState(false);
  const [mobileExpanded, setMobileExpanded] = useState(false);
  const isMobile = useSyncExternalStore(
    subscribeToMobile,
    getIsMobile,
    getServerIsMobile,
  );
  const collapsed = isMobile ? !mobileExpanded : desktopCollapsed;
  const [createOrgOpen, setCreateOrgOpen] = useState(false);
  const [newOrgName, setNewOrgName] = useState("");

  const inAccountRoute = pathname.startsWith("/settings");
  const inOrgSettingsRoute = !inAccountRoute && pathname.includes("/settings");
  const [settingsView, setSettingsView] = useState(inOrgSettingsRoute);

  useEffect(() => {
    setSettingsView(inOrgSettingsRoute);
  }, [inOrgSettingsRoute]);

  useEffect(() => {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === "true") setCollapsed(true);
  }, []);

  const orgBase = `/org/${orgId}`;
  const projectBase = resolvedProjectId
    ? `${orgBase}/project/${resolvedProjectId}`
    : null;

  const projectHome = projectBase ?? orgBase;

  const projectNav = useMemo<NavItem[]>(
    () => [
      {
        label: "Home",
        href: projectHome,
        icon: <LayoutDashboard className="h-4 w-4" />,
        exact: true,
      },
      {
        label: "Traces",
        href: projectBase ? `${projectBase}/traces` : orgBase,
        icon: <ListTree className="h-4 w-4" />,
      },
      {
        label: "Sessions",
        href: projectBase ? `${projectBase}/sessions` : orgBase,
        icon: <Layers className="h-4 w-4" />,
      },
      {
        label: "Evaluations",
        href: projectBase ? `${projectBase}/evaluations` : orgBase,
        icon: <FlaskConical className="h-4 w-4" />,
      },
      {
        label: "Miner",
        href: projectBase ? `${projectBase}/miner` : orgBase,
        icon: <Pickaxe className="h-4 w-4" />,
      },
      {
        label: "Analytics",
        href: projectBase ? `${projectBase}/analytics` : orgBase,
        icon: <BarChart3 className="h-4 w-4" />,
      },
    ],
    [orgBase, projectBase, projectHome],
  );

  const orgSettingsGroups = useMemo<NavItem[][]>(
    () => [
      [
        {
          label: "API Keys",
          href: `${orgBase}/settings/api-keys`,
          icon: <KeyRound className="h-4 w-4" />,
        },
        {
          label: "Projects",
          href: `${orgBase}/settings/projects`,
          icon: <FolderKanban className="h-4 w-4" />,
        },
      ],
      [
        {
          label: "Plans",
          href: `${orgBase}/settings/plans`,
          icon: <Sparkles className="h-4 w-4" />,
        },
        {
          label: "Billing",
          href: `${orgBase}/settings/billing`,
          icon: <CreditCard className="h-4 w-4" />,
        },
      ],
      [
        {
          label: "Members",
          href: `${orgBase}/settings/members`,
          icon: <Users className="h-4 w-4" />,
        },
        {
          label: "Organization",
          href: `${orgBase}/settings/organization`,
          icon: <SlidersHorizontal className="h-4 w-4" />,
        },
      ],
    ],
    [orgBase],
  );

  const accountNav = useMemo<NavItem[]>(
    () => [
      {
        label: "Account",
        href: "/settings/account",
        icon: <CircleUser className="h-4 w-4" />,
      },
      {
        label: "Invitations",
        href: "/settings/invitations",
        icon: <Mail className="h-4 w-4" />,
      },
    ],
    [],
  );

  function isActive(item: NavItem): boolean {
    if (item.exact) return pathname === item.href;
    return (
      pathname.startsWith(item.href) &&
      item.href !== orgBase &&
      item.href !== projectHome
    );
  }

  function toggleCollapsed() {
    if (isMobile) {
      setMobileExpanded((value) => !value);
      return;
    }
    const next = !collapsed;
    setCollapsed(next);
    localStorage.setItem(STORAGE_KEY, String(next));
  }

  function openSettings() {
    setSettingsView(true);
    router.push(`${orgBase}/settings`);
  }

  function exitSettings() {
    setSettingsView(false);
    router.push(projectHome);
  }

  function switchOrg(newOrgId: string) {
    if (newOrgId === orgId) return;
    const activeTab = orgSettingsGroups.flat().find(isActive);
    const settingsPath = activeTab?.href.slice(orgBase.length) ?? "/settings";
    router.push(`/org/${newOrgId}${settingsPath}`);
  }

  function switchProject(newProjectId: string) {
    const projectSection = pathname.match(/\/project\/[^/]+\/(.*)/);
    const section = projectSection?.[1];
    const target = section
      ? `${orgBase}/project/${newProjectId}/${section}`
      : `${orgBase}/project/${newProjectId}`;
    router.push(target);
  }

  async function handleCreateOrg() {
    if (!newOrgName.trim()) return;
    try {
      const org = await createOrganization({ name: newOrgName.trim() });
      toast({ title: "Organization created", variant: "success" });
      setNewOrgName("");
      refetchOrgs();
      router.push(`/org/${org.id}/settings/organization`);
    } catch (err) {
      toast({ title: extractErrorMessage(err), variant: "error" });
      throw err;
    }
  }

  const currentProjectName = resolvedProjectId
    ? projects.find((p) => p.id === resolvedProjectId)?.name
    : null;

  const subQuery = useQuery({
    queryKey: queryKeys.subscriptions.current(orgId),
    queryFn: () => getSubscription(orgId),
    enabled: !!orgId,
    staleTime: 300_000,
  });
  const isHobby = subQuery.data?.plan === SubscriptionPlan.HOBBY;

  const displayName = user?.displayName || user?.email?.split("@")[0] || "User";
  const displayEmail = user?.email || "";

  return (
    <Tooltip.Provider delayDuration={0}>
      <aside
        className={cn(
          "flex shrink-0 flex-col h-full bg-surface border-r border-border transition-all duration-200",
          collapsed ? "w-14" : "w-56",
        )}
      >
        {/* ── Header (h-12 to match TopBar) ──────────────────────── */}
        <div className="flex items-center justify-between px-3 h-12 border-b border-divider">
          {!collapsed && (inAccountRoute || settingsView) ? (
            <button
              onClick={exitSettings}
              className="flex items-center gap-2 text-sm font-mono text-primary tracking-tight hover:text-text transition-colors"
            >
              <Image
                src="/favicon-96x96.png"
                alt=""
                width={18}
                height={18}
                className="flex-shrink-0"
              />
              <span>PandaProbe</span>
            </button>
          ) : !collapsed ? (
            <Link
              href={projectHome}
              className="flex items-center gap-2 text-sm font-mono text-primary tracking-tight"
            >
              <Image
                src="/favicon-96x96.png"
                alt=""
                width={18}
                height={18}
                className="flex-shrink-0"
              />
              PandaProbe
            </Link>
          ) : null}
          <button
            onClick={toggleCollapsed}
            aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}
            className={`${collapsed ? "p-2" : "p-0"} text-text-muted hover:text-text transition-colors`}
          >
            {collapsed ? (
              <ChevronRight className="h-4 w-4" />
            ) : (
              <ChevronLeft className="h-4 w-4" />
            )}
          </button>
        </div>

        {/* ── Navigation ─────────────────────────────────────────── */}
        <nav className="flex-1 py-2 overflow-y-auto">
          {(inAccountRoute || settingsView) && (
            <SettingsBackButton
              label={projectBase ? "Back to project" : "Back to home"}
              collapsed={collapsed}
              onClick={exitSettings}
            />
          )}
          {inAccountRoute ? (
            <div className="space-y-0.5 mt-1">
              {accountNav.map((item) => (
                <NavLink
                  key={item.label}
                  item={item}
                  collapsed={collapsed}
                  active={isActive(item)}
                />
              ))}
            </div>
          ) : settingsView ? (
            <>
              {/* Org switcher at top of settings view */}
              <SwitcherDropdown
                label={activeOrg?.name ?? "Select org"}
                icon={<Building2 className="h-4 w-4" />}
                items={organizations.map((o) => ({ id: o.id, name: o.name }))}
                activeId={activeOrg?.id ?? null}
                onSelect={switchOrg}
                collapsed={collapsed}
                footerAction={{
                  label: "New Organization",
                  icon: <Plus className="h-3.5 w-3.5" />,
                  onSelect: () => setCreateOrgOpen(true),
                }}
              />

              <div className="mt-1 space-y-2">
                {orgSettingsGroups.map((group) => (
                  <div key={group[0].href} className="space-y-0.5">
                    {group.map((item) => (
                      <NavLink
                        key={item.href}
                        item={item}
                        collapsed={collapsed}
                        active={isActive(item)}
                      />
                    ))}
                  </div>
                ))}
              </div>
            </>
          ) : (
            <>
              {/* Project switcher at top of main view */}
              {projects.length > 0 ? (
                <SwitcherDropdown
                  label={currentProjectName ?? "Select project"}
                  icon={<FolderKanban className="h-4 w-4" />}
                  items={projects.map((p) => ({ id: p.id, name: p.name }))}
                  activeId={resolvedProjectId}
                  onSelect={switchProject}
                  collapsed={collapsed}
                />
              ) : !collapsed ? (
                <div className="px-3 py-2 text-xs font-mono text-text-muted">
                  No projects yet
                </div>
              ) : null}

              <div className="space-y-0.5 mt-1">
                {projectNav.map((item) => (
                  <NavLink
                    key={item.label}
                    item={item}
                    collapsed={collapsed}
                    active={isActive(item)}
                  />
                ))}
              </div>
            </>
          )}
        </nav>

        {/* ── Bottom action buttons ───────────────────────────────── */}
        {!inAccountRoute && !settingsView && (
          <div className="pb-2 space-y-0.5">
            {isHobby && (
              <Tooltip.Root>
                <Tooltip.Trigger asChild>
                  <Link
                    href={`${orgBase}/settings/plans`}
                    className={cn(
                      "flex items-center gap-3 px-3 py-2 text-sm font-mono text-text-dim hover:text-text hover:bg-surface-hi transition-colors",
                      collapsed && "justify-center px-2",
                    )}
                  >
                    <Sparkles className="h-4 w-4" />
                    {!collapsed && <span>Upgrade</span>}
                  </Link>
                </Tooltip.Trigger>
                {collapsed && (
                  <Tooltip.Portal>
                    <Tooltip.Content
                      side="right"
                      sideOffset={8}
                      className="z-50 bg-surface border border-border px-2 py-1 text-xs font-mono text-text"
                    >
                      Upgrade
                    </Tooltip.Content>
                  </Tooltip.Portal>
                )}
              </Tooltip.Root>
            )}
            <Tooltip.Root>
              <Tooltip.Trigger asChild>
                <Button
                  variant="ghost"
                  onClick={openSettings}
                  aria-label={ORG_SETTINGS_LABEL}
                  className={cn(
                    "w-full justify-start gap-3 px-3 py-2",
                    collapsed && "justify-center px-2",
                  )}
                >
                  <Settings className="h-4 w-4" />
                  {!collapsed && <span>{ORG_SETTINGS_LABEL}</span>}
                </Button>
              </Tooltip.Trigger>
              {collapsed && (
                <Tooltip.Portal>
                  <Tooltip.Content
                    side="right"
                    sideOffset={8}
                    className="z-50 bg-surface border border-border px-2 py-1 text-xs font-mono text-text"
                  >
                    {ORG_SETTINGS_LABEL}
                  </Tooltip.Content>
                </Tooltip.Portal>
              )}
            </Tooltip.Root>
          </div>
        )}

        {/* ── Footer ─────────────────────────────────────────────── */}
        <div className="border-t border-divider py-2">
          {/* User menu */}
          {authEnabled && user ? (
            <DropdownMenu.Root>
              <DropdownMenu.Trigger
                className={cn(
                  "flex items-center gap-2 w-full px-3 py-2 text-xs font-mono text-text-dim hover:text-text hover:bg-surface-hi transition-colors",
                  collapsed && "justify-center px-2",
                )}
              >
                <CircleUser className="h-4 w-4 flex-shrink-0" />
                {!collapsed && <span className="truncate">{displayName}</span>}
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                <DropdownMenu.Content
                  side="top"
                  align="center"
                  sideOffset={8}
                  className="z-50 w-[calc(14rem-16px)] bg-surface border border-border p-1 shadow-lg"
                >
                  <div className="px-2 py-2 border-b border-divider mb-1 ph-no-capture">
                    <p className="text-xs font-mono text-text truncate">
                      {displayName}
                    </p>
                    <p className="text-caption font-mono text-text-muted truncate">
                      {displayEmail}
                    </p>
                  </div>
                  <DropdownMenu.Item
                    className="flex items-center gap-2 px-2 py-1.5 text-xs font-mono text-text-dim hover:text-text hover:bg-surface-hi cursor-pointer outline-none"
                    onSelect={() => router.push("/settings/account")}
                  >
                    <Mail className="h-3.5 w-3.5" />
                    Account & Invitations
                  </DropdownMenu.Item>
                  <DropdownMenu.Item
                    className="flex items-center gap-2 px-2 py-1.5 text-xs font-mono text-text-dim hover:text-text hover:bg-surface-hi cursor-pointer outline-none"
                    onSelect={() => window.open(DOCS_URL, "_blank")}
                  >
                    <Book className="h-3.5 w-3.5" />
                    Documentation
                  </DropdownMenu.Item>
                  <DropdownMenu.Item
                    className="flex items-center gap-2 px-2 py-1.5 text-xs font-mono text-text-dim hover:text-text hover:bg-surface-hi cursor-pointer outline-none"
                    onSelect={() =>
                      window.open("mailto:support@pandaprobe.com", "_blank")
                    }
                  >
                    <Bug className="h-3.5 w-3.5" />
                    Report a bug
                  </DropdownMenu.Item>
                  <DropdownMenu.Separator className="my-1 mx-1 border-t border-divider" />
                  <DropdownMenu.Item
                    className="flex items-center gap-2 px-2 py-1.5 text-xs font-mono text-text-dim hover:text-text hover:bg-surface-hi cursor-pointer outline-none"
                    onSelect={() => signOut()}
                  >
                    <LogOut className="h-3.5 w-3.5" />
                    Sign out
                  </DropdownMenu.Item>
                </DropdownMenu.Content>
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
          ) : !authEnabled ? (
            <div
              className={cn(
                "flex items-center gap-2 px-3 py-2 text-xs font-mono text-text-muted",
                collapsed && "justify-center px-2",
              )}
            >
              <CircleUser className="h-4 w-4 flex-shrink-0" />
              {!collapsed && <span>Dev User</span>}
            </div>
          ) : null}
        </div>
      </aside>

      <FormDialog
        open={createOrgOpen}
        onOpenChange={(v) => {
          setCreateOrgOpen(v);
          if (!v) setNewOrgName("");
        }}
        title="Create Organization"
        description="Organizations are isolated workspaces for your projects, traces, and team members. You can own up to 2 organizations."
        submitLabel="Create"
        submitDisabled={!newOrgName.trim()}
        onSubmit={handleCreateOrg}
      >
        <div>
          <label className="text-xs font-mono text-text-muted block mb-1">
            Organization Name
          </label>
          <Input
            value={newOrgName}
            onChange={(e) => setNewOrgName(e.target.value)}
            placeholder="My Organization"
            autoFocus
          />
        </div>
      </FormDialog>
    </Tooltip.Provider>
  );
}
