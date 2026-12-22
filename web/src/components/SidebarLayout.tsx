import { useSyncExternalStore, type ComponentPropsWithoutRef, type ReactNode } from "react";
import type { SidebarController } from "../sidebar-state";
import { PanelWidthContext, usePanelWidthPreference } from "../use-panel-width";

export function SidebarState({ controller, children }: {
  controller: SidebarController; children: (open: boolean) => ReactNode;
}) {
  const open = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);
  return children(open);
}

export function SidebarShell({ controller, panelOpen = false, className = "", ...props }: {
  controller: SidebarController;
  panelOpen?: boolean;
} & ComponentPropsWithoutRef<"div">) {
  const open = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);
  const { shell, setWidth } = usePanelWidthPreference(open && panelOpen);
  return <PanelWidthContext.Provider value={setWidth}>
    <div {...props} ref={shell} className={`shell${open ? " sidebar-open" : ""}${panelOpen ? " panel-open" : ""}${className ? ` ${className}` : ""}`} />
  </PanelWidthContext.Provider>;
}
